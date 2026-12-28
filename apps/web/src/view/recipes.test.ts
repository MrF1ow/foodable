import { expect, test } from "bun:test";
import type { ApiSchemas } from "@foodable/contract";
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
