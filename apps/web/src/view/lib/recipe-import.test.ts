import { join } from "node:path";
import { test, expect } from "bun:test";
import { IMPORT_MESSAGES } from "../../copy/recipe-import.js";
import { TOASTS } from "../../copy/toasts.js";

import {
    importOutcomeMessage,
    importOutcomeMessageKey,
    importOutcomeParts,
    importReviewCount,
    isNotMeasuredNote,
    type RecipeImport,
    type RecipeImportOutcome,
    type RecipeImportStatus,
    verifyRecipe,
} from "./recipe-import.js";
import { type Recipe, type RecipeIngredient } from "./recipes.js";

const FIXTURE_DIR = join(import.meta.dir, "fixtures/recipe-pages");
const FIXTURES = new Map<string, string>();
for await (const file of new Bun.Glob("*.html").scan(FIXTURE_DIR)) {
    FIXTURES.set(file, await Bun.file(join(FIXTURE_DIR, file)).text());
}
const CAPTION_DIR = join(import.meta.dir, "fixtures/captions");

const CAPTIONS = new Map<string, string>();
for await (const file of new Bun.Glob("*.txt").scan(CAPTION_DIR)) {
    CAPTIONS.set(file, await Bun.file(join(CAPTION_DIR, file)).text());
}

const HH = "11111111-1111-1111-1111-111111111111";
const USER = "00000000-0000-0000-0000-0000000000a1";

function baseRecipe(overrides: Partial<Recipe> = {}): Recipe {
    return {
        id: "r1",
        householdId: HH,
        creatorId: USER,
        name: "Soup",
        yieldPortions: 2,
        instructions: "1. Simmer.",
        sourceUrl: null,
        tags: [],
        notes: null,
        prepMinutes: null,
        cookMinutes: null,
        verification: "unverified",
        updatedAt: "2026-01-01T00:00:00.000Z",
        ...overrides,
    };
}

function ingredient(
    overrides: Partial<RecipeIngredient> = {},
): RecipeIngredient {
    return {
        id: "i1",
        householdId: HH,
        recipeId: "r1",
        kind: "food",
        displayName: "Salt",
        quantity: { amount: 1, unit: "g" },
        foodId: "f1",
        sortOrder: 0,
        note: null,
        ...overrides,
    };
}

test("verifyRecipe passes for a complete recipe without nutrition", () => {
    const result = verifyRecipe(baseRecipe(), [ingredient()], {
        recipeId: "r1",
        householdId: HH,
        sourceKind: "text",
        sourceUrl: null,
        sourceText: "paste",
        sourceTextOrigin: "pasted",
        transcript: null,
        credit: null,
        unresolvedLines: [],
        problems: [],
        dismissedMentions: [],
        importedAt: "2026-01-01T00:00:00.000Z",
    });
    expect(result.verified).toBe(true);
    expect(result.problems).toEqual([]);
});

test("verifyRecipe failing rules", () => {
    expect(
        verifyRecipe(baseRecipe({ name: "  " }), [], null).problems[0]?.code,
    ).toBe("no_name");
    expect(verifyRecipe(baseRecipe(), [], null).problems[0]?.code).toBe(
        "no_ingredients",
    );
    expect(
        verifyRecipe(baseRecipe(), [ingredient({ foodId: null })], null)
            .problems[0]?.code,
    ).toBe("ingredient_no_food");
    expect(
        verifyRecipe(
            baseRecipe(),
            [ingredient({ quantity: null, note: null })],
            null,
        ).problems[0]?.code,
    ).toBe("ingredient_no_amount");
    expect(
        verifyRecipe(
            baseRecipe(),
            [ingredient({ quantity: null, note: "to taste" })],
            null,
        ).verified,
    ).toBe(true);
    expect(
        verifyRecipe(baseRecipe(), [ingredient()], {
            recipeId: "r1",
            householdId: HH,
            sourceKind: "text",
            sourceUrl: null,
            sourceText: null,
            sourceTextOrigin: null,
            transcript: null,
            credit: null,
            unresolvedLines: ["bad line"],
            problems: [],
            dismissedMentions: [],
            importedAt: "2026-01-01T00:00:00.000Z",
        }).problems[0]?.code,
    ).toBe("unresolved_lines");
    expect(
        verifyRecipe(baseRecipe({ instructions: null }), [ingredient()], null)
            .problems[0]?.code,
    ).toBe("no_instructions");
});
function importWith(
    unresolvedLines: string[],
    problems: RecipeImport["problems"],
): RecipeImport {
    return {
        recipeId: "r1",
        householdId: HH,
        sourceKind: "text",
        sourceUrl: null,
        sourceText: null,
        sourceTextOrigin: null,
        transcript: null,
        credit: null,
        unresolvedLines,
        problems,
        dismissedMentions: [],
        importedAt: "2026-01-01T00:00:00.000Z",
    };
}

const SHRIMP_READ = {
    code: "unresolved_lines" as const,
    message: "stored",
    ingredientId: null,
    reason: "not_found" as const,
    name: "shrimp",
    amount: 1,
    unit: "lb",
    note: "peeled",
};

test("a not-found line says what the api says and keeps what was read", () => {
    const result = verifyRecipe(
        baseRecipe(),
        [ingredient()],
        importWith(
            ["1 lb shrimp, peeled"],
            [{ ...SHRIMP_READ, line: "1 lb shrimp, peeled" }],
        ),
    );
    expect(result.problems).toEqual([
        {
            code: "unresolved_lines",
            message:
                '"1 lb shrimp, peeled" was not found. Pick a food for it, or add one.',
            ingredientId: null,
            line: "1 lb shrimp, peeled",
            reason: "not_found",
            name: "shrimp",
            amount: 1,
            unit: "lb",
            note: "peeled",
        },
    ]);
});

test("a line with no reason, or an old draft with no problems stored, is still unreadable", () => {
    for (const stored of [
        [{ ...SHRIMP_READ, line: "a pinch of love", reason: undefined }],
        [],
    ]) {
        const [problem] = verifyRecipe(
            baseRecipe(),
            [ingredient()],
            importWith(["a pinch of love"], stored),
        ).problems;
        expect(problem).toEqual({
            code: "unresolved_lines",
            message: '"a pinch of love" couldn\'t be read as an ingredient.',
            ingredientId: null,
            line: "a pinch of love",
        });
    }
});

test("both kinds together each keep their own message", () => {
    const { problems } = verifyRecipe(
        baseRecipe(),
        [ingredient()],
        importWith(
            ["a pinch of love", "1 lb shrimp, peeled"],
            [
                {
                    code: "unresolved_lines",
                    message: "stored",
                    ingredientId: null,
                    line: "a pinch of love",
                },
                { ...SHRIMP_READ, line: "1 lb shrimp, peeled" },
            ],
        ),
    );
    expect(problems.map((p) => [p.line, p.reason])).toEqual([
        ["a pinch of love", undefined],
        ["1 lb shrimp, peeled", "not_found"],
    ]);
    expect(problems[0]!.message).toContain("couldn't be read");
    expect(problems[1]!.message).toContain("was not found");
});

test("two equal lines each take their own read, in order", () => {
    const { problems } = verifyRecipe(
        baseRecipe(),
        [ingredient()],
        importWith(
            ["1 cup rice", "1 cup rice"],
            [
                {
                    ...SHRIMP_READ,
                    line: "1 cup rice",
                    name: "short grain rice",
                    unit: "cup",
                    amount: 1,
                },
                {
                    ...SHRIMP_READ,
                    line: "1 cup rice",
                    name: "basmati",
                    unit: "cup",
                    amount: 1,
                },
            ],
        ),
    );
    expect(problems.map((p) => p.name)).toEqual([
        "short grain rice",
        "basmati",
    ]);
});

test("a name with quotes and brackets is kept as read, not changed", () => {
    const line = '2 "big" <ripe> shrimp & more';
    const [problem] = verifyRecipe(
        baseRecipe(),
        [ingredient()],
        importWith(
            [line],
            [{ ...SHRIMP_READ, line, name: 'big "ripe" <shrimp>' }],
        ),
    ).problems;
    expect(problem!.message).toBe(
        `"${line}" was not found. Pick a food for it, or add one.`,
    );
    expect(problem!.name).toBe('big "ripe" <shrimp>');
});

test("only a not-measured phrase counts as an explicit missing amount", () => {
    expect(isNotMeasuredNote("to taste")).toBe(true);
    expect(isNotMeasuredNote("Salt and pepper, to  taste")).toBe(true);
    expect(isNotMeasuredNote("for garnish")).toBe(true);
    expect(isNotMeasuredNote("boneless")).toBe(false);
    expect(isNotMeasuredNote("awesome")).toBe(false);
    expect(isNotMeasuredNote("")).toBe(false);
    expect(isNotMeasuredNote(null)).toBe(false);
    const prep = verifyRecipe(
        baseRecipe(),
        [ingredient({ quantity: null, note: "boneless" })],
        null,
    );
    expect(prep.verified).toBe(false);
    expect(prep.problems.map((row) => row.code)).toEqual([
        "ingredient_no_amount",
    ]);
});

test("importReviewCount phrasing", () => {
    expect(
        importReviewCount([
            {
                code: "ingredient_no_amount",
                message: "a",
                ingredientId: "1",
                line: null,
            },
            {
                code: "ingredient_no_amount",
                message: "b",
                ingredientId: "2",
                line: null,
            },
        ]),
    ).toBe("2 ingredients");
    expect(
        importReviewCount([
            {
                code: "ingredient_no_amount",
                message: "a",
                ingredientId: "1",
                line: null,
            },
        ]),
    ).toBe("1 ingredient");
    expect(
        importReviewCount([
            {
                code: "no_instructions",
                message: "Add the steps.",
                ingredientId: null,
                line: null,
            },
        ]),
    ).toBe("the steps");
});

const ALL_IMPORT_STATUSES: RecipeImportStatus[] = [
    "imported",
    "unverified_needs_review",
    "paste_needed",
    "no_recipe_in_text",
    "no_recipe_on_page",
    "robots_disallowed",
    "site_refused",
    "not_found",
    "timeout",
    "duplicate",
    "invalid_link",
];

function importOutcome(
    status: RecipeImportStatus,
    over: Partial<RecipeImportOutcome> = {},
): RecipeImportOutcome {
    return {
        status,
        recipeId: status === "duplicate" ? "r-dup" : "r1",
        recipeName: "Test Soup",
        verification: status === "imported" ? "verified" : "unverified",
        problems: [],
        source: {
            kind: "website",
            url: "https://example.com/r",
            label: "example.com",
        },
        unresolvedLines: [],
        readerFailure: null,
        fromMemory: false,
        rememberedUntil: null,
        ...over,
    };
}

const twoProblems: RecipeImportOutcome["problems"] = [
    {
        code: "ingredient_no_amount",
        message: "x",
        ingredientId: "i1",
        line: null,
    },
    {
        code: "ingredient_no_amount",
        message: "y",
        ingredientId: "i2",
        line: null,
    },
];
const oneProblem = twoProblems.slice(0, 1);
const instagram = {
    kind: "instagram",
    url: "https://www.instagram.com/p/x/",
    label: "Instagram",
} as const;

// The text of every outcome, word for word: the web import sheet shows it
// inline and the MCP import tools return it as `message`, and neither may
// drift when the copy moves between files.
const OUTCOME_MESSAGES: [string, RecipeImportOutcome, string][] = [
    [
        "imported",
        importOutcome("imported"),
        "Imported Test Soup from example.com as a draft. Save it to keep it.",
    ],
    [
        "unverified, two ingredients",
        importOutcome("unverified_needs_review", { problems: twoProblems }),
        "Imported as a draft: 2 ingredients need checking.",
    ],
    [
        "unverified, one ingredient",
        importOutcome("unverified_needs_review", { problems: oneProblem }),
        "Imported as a draft: 1 ingredient needs checking.",
    ],
    [
        "paste needed, social",
        importOutcome("paste_needed", { source: instagram }),
        "Paste the Instagram caption below.",
    ],
    [
        "paste needed, website",
        importOutcome("paste_needed"),
        "Paste the recipe from example.com below.",
    ],
    [
        "paste needed, reader failed",
        importOutcome("paste_needed", {
            source: instagram,
            readerFailure: "Could not read caption.",
        }),
        "Paste the Instagram caption below. Could not read caption.",
    ],
    [
        "no recipe in text",
        importOutcome("no_recipe_in_text"),
        "This caption doesn't contain a recipe. If it's in the photos, type it in or send a screenshot to your agent.",
    ],
    [
        "no recipe on page",
        importOutcome("no_recipe_on_page"),
        "This page doesn't publish its recipe in a form we can read. Paste the recipe instead.",
    ],
    [
        "robots disallowed",
        importOutcome("robots_disallowed"),
        "This site asks apps not to read this page. Paste the recipe instead.",
    ],
    [
        "site refused",
        importOutcome("site_refused"),
        "The site refused the request. Paste the recipe instead.",
    ],
    [
        "site refused, remembered",
        importOutcome("site_refused", { fromMemory: true }),
        "This site refused Foodable recently. Paste the recipe instead.",
    ],
    [
        "not found",
        importOutcome("not_found"),
        "That page doesn't exist anymore.",
    ],
    [
        "not found, remembered",
        importOutcome("not_found", { fromMemory: true }),
        "That page doesn't exist anymore.",
    ],
    ["timeout", importOutcome("timeout"), "The page took too long to respond."],
    ["duplicate", importOutcome("duplicate"), "You already imported this."],
    [
        "invalid link",
        importOutcome("invalid_link"),
        "That doesn't look like a web link.",
    ],
];

test("importOutcomeMessage keeps its exact text for every outcome", () => {
    for (const [name, outcome, expected] of OUTCOME_MESSAGES) {
        expect(importOutcomeMessage(outcome), name).toBe(expected);
    }
});

test("importOutcomeParts splits each outcome into a headline and an optional reason that join back into its message", () => {
    for (const [name, outcome, expected] of OUTCOME_MESSAGES) {
        const { headline, reason } = importOutcomeParts(outcome);
        expect(headline, name).not.toBe("");
        expect(reason === undefined || reason !== "", name).toBe(true);
        expect(reason ? `${headline} ${reason}` : headline, name).toBe(
            expected,
        );
    }
    expect(importOutcomeParts(importOutcome("robots_disallowed"))).toEqual({
        headline: "This site asks apps not to read this page.",
        reason: "Paste the recipe instead.",
    });
    expect(importOutcomeParts(importOutcome("not_found"))).toEqual({
        headline: "That page doesn't exist anymore.",
    });
    expect(
        importOutcomeParts(
            importOutcome("paste_needed", {
                source: instagram,
                readerFailure: "Could not read caption.",
            }),
        ),
    ).toEqual({
        headline: "Paste the Instagram caption below.",
        reason: "Could not read caption.",
    });
});

test("importOutcomeMessageKey reads duplicate from TOASTS and the rest from IMPORT_MESSAGES", () => {
    expect(importOutcomeMessageKey(importOutcome("duplicate"))).toBe(
        "duplicate",
    );
    expect(importOutcomeMessage(importOutcome("duplicate"))).toBe(
        TOASTS["recipes.import.duplicate"].text,
    );
    expect(
        importOutcomeMessageKey(
            importOutcome("paste_needed", {
                source: instagram,
                readerFailure: "Could not read caption.",
            }),
        ),
    ).toBe("paste_needed_reader");
    for (const [, outcome] of OUTCOME_MESSAGES) {
        const key = importOutcomeMessageKey(outcome);
        if (key !== "duplicate") {
            expect(IMPORT_MESSAGES[key].headline).toBeString();
        }
    }
    // The import outcomes are not toasts any more.
    for (const key of Object.keys(TOASTS)) {
        if (key.startsWith("recipes.import.")) {
            expect(key).toBe("recipes.import.duplicate");
        }
    }
});
test("every import status has a message with no placeholder left unfilled", () => {
    for (const status of ALL_IMPORT_STATUSES) {
        const outcome = importOutcome(status, {
            problems: status === "unverified_needs_review" ? twoProblems : [],
        });
        const msg = importOutcomeMessage(outcome);
        expect(msg.length).toBeGreaterThan(0);
        expect(msg).not.toMatch(/\{[a-z_]+\}/);
    }
});
