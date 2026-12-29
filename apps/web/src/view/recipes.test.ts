import { expect, test } from "bun:test";
import type { ApiSchemas } from "@foodable/contract";
import {
    decodeGroceryPick,
    encodeGroceryPick,
    groceryAddMessage,
    groceryToastOf,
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

test("the message names what was added and the new total of a line that went up", () => {
    const message = groceryAddMessage(
        answerOf({
            added: [lineOf(GARLIC, "Garlic")],
            raised: [lineOf(RICE, "Rice", 8, "cup")],
        }),
        sent,
        say,
    );
    expect(message).toEqual({
        sentences: [
            "Added to groceries: Garlic.",
            "Now on the list: Rice 8 cup.",
        ],
        kind: "success",
    });
});

test("a food no longer missing says so and that ticking again adds it anyway; a gone food is named from the sheet", () => {
    const message = groceryAddMessage(
        answerOf({
            added: [lineOf(RICE, "Rice")],
            on_list: [
                {
                    food_id: GARLIC,
                    display_name: "Garlic",
                    existing_line_id: "l",
                },
            ],
            skipped: [
                { food_id: EGGS, display_name: "", reason: "Unknown food." },
            ],
        }),
        sent,
        say,
    );
    expect(message.sentences).toEqual([
        "Added to groceries: Rice.",
        "No longer missing: Garlic. Tick again to add anyway.",
        "Not added: Eggs (gone).",
    ]);
    expect(message.kind).toBe("warning");
});

test("a skipped food with no longer-missing reason is not added, with the api's reason", () => {
    const message = groceryAddMessage(
        answerOf({
            skipped: [
                {
                    food_id: GARLIC,
                    display_name: "Garlic",
                    reason: "No longer missing.",
                },
                {
                    food_id: EGGS,
                    display_name: "Eggs",
                    reason: "Amount is too large.",
                },
            ],
        }),
        sent,
        say,
    );
    expect(message.sentences).toEqual([
        "No longer missing: Garlic. Tick again to add anyway.",
        "Not added: Eggs (amount is too large).",
    ]);
});

test("a message warns only when a ticked food really wasn't added", () => {
    const covered = {
        food_id: GARLIC,
        display_name: "Garlic",
        reason: "No longer missing.",
    };
    const gone = { ...covered, reason: "Unknown food." };
    const added = [lineOf(RICE, "Rice")];
    const kindOf = (over: Parameters<typeof answerOf>[0]) =>
        groceryAddMessage(answerOf(over), sent, say).kind;
    expect(kindOf({ added })).toBe("success");
    expect(kindOf({ added, repeated: true })).toBe("success");
    expect(kindOf({ added, skipped: [covered] })).toBe("success");
    expect(kindOf({ added, skipped: [gone] })).toBe("warning");
    expect(kindOf({ skipped: [covered] })).toBe("warning");
});

test("a repeated answer says Already added only when something was added, and names what this send added beyond it as not added", () => {
    const again = groceryAddMessage(
        answerOf({
            repeated: true,
            added: [lineOf(GARLIC, "Garlic")],
            not_added: [{ food_id: EGGS, display_name: "Eggs", unit: "each" }],
        }),
        sent,
        say,
    );
    expect(again.sentences).toEqual([
        "Already added: Garlic. Tick again to add more.",
        "Not added: Eggs.",
    ]);
    expect(again.kind).toBe("warning");
    // The first send added nothing: no "Already added".
    const none = groceryAddMessage(
        answerOf({
            repeated: true,
            on_list: [
                {
                    food_id: GARLIC,
                    display_name: "Garlic",
                    existing_line_id: "l",
                },
            ],
        }),
        sent,
        say,
    );
    expect(none.sentences.join(" ")).not.toContain("Already added");
});

test("a food gone by the time of a repeat is still named, from what the sheet sent", () => {
    const message = groceryAddMessage(
        answerOf({
            repeated: true,
            not_added: [{ food_id: EGGS, display_name: "", unit: "each" }],
        }),
        sent,
        say,
    );
    expect(message.sentences).toContain("Not added: Eggs.");
});

test("a long list names as many foods as fit, then how many more", () => {
    const names = Array.from(
        { length: 12 },
        (_, i) => `Ingredient number ${i + 1}`,
    );
    const message = groceryAddMessage(
        answerOf({
            added: names.map((name, i) => lineOf(`food-${i}`, name)),
        }),
        [],
        say,
    );
    const [only] = message.sentences;
    expect(message.sentences).toHaveLength(1);
    expect(only!.length).toBeLessThanOrEqual(80);
    expect(only).toMatch(
        /^Added to groceries: Ingredient number 1,.* and \d+ more\.$/,
    );
    const shown = (only!.match(/Ingredient number/g) ?? []).length;
    expect(only).toContain(`and ${12 - shown} more.`);
});

test("an answer that added nothing and left nothing out says nothing was added", () => {
    expect(groceryAddMessage(answerOf(), sent, say)).toEqual({
        sentences: ["Nothing was added."],
        kind: "warning",
    });
});

test("a message stays long enough to read: three seconds a sentence", () => {
    const toastOf = (sentences: string[]) =>
        groceryToastOf({ sentences, kind: "success" });
    expect(toastOf(["One."])).toEqual({
        key: "missing.sheet.1",
        params: { s1: "One." },
        dismissMs: 3000,
    });
    expect(toastOf(["One.", "Two.", "Three."]).dismissMs).toBe(9000);
});

test("a name too long for the message is cut itself, never the words after it", () => {
    const long =
        "Bonne Maman Four Fruits Preserves Family Size Original Recipe";
    const said = (names: string[]) =>
        groceryAddMessage(
            answerOf({
                repeated: true,
                added: names.map((name) => lineOf(GARLIC, name)),
            }),
            [],
            say,
        ).sentences[0] ?? "";
    expect(said([long])).toMatch(
        /^Already added: Bonne Maman .*…\. Tick again to add more\.$/,
    );
    expect(said([long, "Rice", "Eggs"])).toMatch(
        /^Already added: Bonne Maman .*… and 2 more\. Tick again to add more\.$/,
    );
    for (const names of [[long], [long, "Rice", "Eggs"]]) {
        expect(said(names).length).toBeLessThanOrEqual(80);
    }
});

test("a long name never takes the new total, or why a food was left out, with it", () => {
    const long =
        "Bonne Maman Four Fruits Preserves Family Size Original Recipe";
    const more = `${long} With Extra Fruit`;
    const said = (over: Parameters<typeof answerOf>[0]) =>
        groceryAddMessage(answerOf(over), [], say).sentences[0] ?? "";
    const raised = said({ raised: [lineOf(RICE, more, 8, "cup")] });
    expect(raised).toMatch(/^Now on the list: Bonne Maman .*… 8 cup\.$/);
    const two = said({
        raised: [lineOf(RICE, more, 8, "cup"), lineOf(GARLIC, "Garlic")],
    });
    expect(two).toMatch(
        /^Now on the list: Bonne Maman .*… 8 cup and 1 more\.$/,
    );
    const gone = said({
        skipped: [
            { food_id: EGGS, display_name: more, reason: "Unknown food." },
        ],
    });
    expect(gone).toMatch(/^Not added: Bonne Maman .*… \(gone\)\.$/);
    for (const text of [raised, two, gone]) {
        expect(text.length).toBeLessThanOrEqual(80);
    }
});

test("a food with no name to show is still counted in the message", () => {
    expect(
        groceryAddMessage(
            answerOf({
                added: [lineOf(GARLIC, "")],
                skipped: [
                    {
                        food_id: EGGS,
                        display_name: "",
                        reason: "Unknown food.",
                    },
                ],
            }),
            [],
            say,
        ).sentences,
    ).toEqual(["Added to groceries: a food.", "Not added: a food (gone)."]);
});
