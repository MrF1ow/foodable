import { describe, expect, test } from "bun:test";
import { newFood } from "../../../view/lib/foods.js";
import type { FoodQuality } from "../../../view/lib/foods.js";
import { FIXTURE_APP_CHROME_FLAGS } from "../../../test-support/chrome-flags.js";
import type { AppChromeBase } from "../../attention.js";
import {
    buildPreviewProductPageView,
    renderProductBody,
    renderProductV2Page,
} from "./product.js";
import {
    buildProductScoreSection,
    previewMemberCards,
    productScoreSectionOf,
    renderProductScoreSection,
} from "./product-score.js";

const HH = "hh-1";

const chrome: AppChromeBase = {
    theme: "light",
    flags: FIXTURE_APP_CHROME_FLAGS,
};

function quality(over: Partial<FoodQuality> = {}): FoodQuality {
    return {
        nutriscoreGrade: "a",
        novaGroup: 1,
        ecoscoreGrade: "b",
        additives: [],
        allergensTags: [],
        tracesTags: null,
        ingredientsAnalysisTags: [],
        labelsTags: [],
        fetchedAt: "2026-01-01T00:00:00.000Z",
        ...over,
    };
}

function scoredFood(
    over: Partial<FoodQuality> = {},
    extra: Record<string, unknown> = {},
) {
    return newFood({
        householdId: HH,
        kind: "food",
        name: "Greek yogurt, plain 2%",
        brand: "Fage",
        calories: 59,
        proteinG: 10,
        carbsG: 4,
        fatG: 0.4,
        sugarG: 4,
        saturatedFatG: 2,
        gramsPerEach: 170,
        offQuality: quality(over),
        ...extra,
    });
}

const members = [
    { id: "u1", name: "Ethan Flow", allergens: [] as const, dislikes: [] },
    {
        id: "u2",
        name: "Sam",
        allergens: ["peanut"] as const,
        dislikes: [],
    },
];

/** The breakdown and household rows of a rendered section, as `title: value`. */
function rowsOf(html: string): string[] {
    return [
        ...html.matchAll(
            /fd-item-row__title" title="([^"]*)"[^>]*>[^<]*<\/span><\/span>(?:<span class="fd-item-row__subtitle">[^<]*<\/span>)?<\/span><span class="fd-item-row__value">([^<]*)</g,
        ),
    ].map((m) => `${m[1]}: ${m[2]}`);
}

/** The rows the page draws for a food with this quality and these macros. */
function breakdown(
    over: Partial<FoodQuality> = {},
    extra: Record<string, unknown> = {},
): string[] {
    const food = scoredFood(over, extra);
    const section = buildProductScoreSection(food, [])!;
    return rowsOf(renderProductScoreSection(food, section));
}

describe("renderProductScoreSection", () => {
    test("full data shows score, four parts, and household section", () => {
        const food = scoredFood();
        const cards = previewMemberCards(food, members);
        const section = buildProductScoreSection(food, cards)!;
        const html = renderProductScoreSection(food, section);
        expect(html).toContain("fd-product-score");
        expect(html).toContain("/ 100");
        expect(html).toContain("Your weights: Balanced");
        expect(html).toContain("Why this score");
        expect(html).toContain("Nutri-Score");
        expect(html).toContain("Green-Score");
        expect(html).toContain("For your household");
        expect(html).not.toContain("Scored on");
        expect(html).not.toContain("No data");
        // The help line under the list is cut.
        expect(html).not.toContain("Parts with no data");
    });

    test("the breakdown and the household are flat lists under caps headers", () => {
        const food = scoredFood();
        const section = buildProductScoreSection(
            food,
            previewMemberCards(food, members),
        )!;
        const html = renderProductScoreSection(food, section);
        expect(html).toContain('aria-label="Score breakdown"');
        expect(html).toContain('aria-label="Household members"');
        expect(html.match(/fd-section-header__label/g)?.length).toBe(2);
        expect(html).not.toContain("fd-section-header--rule");
        // Ethan has nothing to flag, so his row has no line under the name.
        expect(html).toContain(">Good<");
        expect(html).not.toContain("No issues found");
    });

    test("breakdown lists sugar before Green-Score", () => {
        const food = scoredFood();
        const section = buildProductScoreSection(
            food,
            previewMemberCards(food, members),
        )!;
        const html = renderProductScoreSection(food, section);
        const sugarAt = html.indexOf(">Sugar<");
        const greenAt = html.indexOf("Green-Score");
        expect(sugarAt).toBeGreaterThan(-1);
        expect(greenAt).toBeGreaterThan(sugarAt);
    });

    test("a nutrient level reads short, as frame 389805: whole grams, no per 100 g", () => {
        const food = scoredFood();
        const section = buildProductScoreSection(
            food,
            previewMemberCards(food, [members[0]!]),
        )!;
        const html = renderProductScoreSection(food, section);
        expect(html).toContain(">2 g · moderate<");
        expect(html).not.toContain("per 100 g");
    });

    test("partial data shows scored on N of 4", () => {
        const food = scoredFood({
            ecoscoreGrade: null,
            additives: null,
        });
        const section = buildProductScoreSection(
            food,
            previewMemberCards(food, members),
            { partsUsed: 2 },
        )!;
        const html = renderProductScoreSection(food, section);
        expect(html).toContain("Scored on 2 of 4");
        expect(html).not.toContain("Your weights");
        expect(html).not.toContain("Parts with no data");
    });

    test("a part with no data is named last, as No data", () => {
        const food = scoredFood({ ecoscoreGrade: null, additives: null });
        const section = buildProductScoreSection(
            food,
            previewMemberCards(food, [members[0]!]),
        )!;
        const html = renderProductScoreSection(food, section);
        const titles = [
            ...html.matchAll(
                /fd-item-row__title" title="([^"]*)"[^>]*>[^<]*<\/span><\/span>(?:<span class="fd-item-row__subtitle">[^<]*<\/span>)?<\/span><span class="fd-item-row__value">([^<]*)</g,
            ),
        ].map((m) => `${m[1]}: ${m[2]}`);
        expect(titles.slice(0, 4)).toEqual([
            "Nutri-Score: A",
            "Processing: NOVA 1 · unprocessed",
            "Sugar: 4 g · low",
            "Saturated fat: 2 g · moderate",
        ]);
        expect(titles.slice(4)).toEqual([
            "Additives: No data",
            "Green-Score: No data",
            "Ethan Flow: Good",
        ]);
    });

    test("no score block when OFF data cannot score", () => {
        const food = scoredFood({
            nutriscoreGrade: null,
            novaGroup: null,
            ecoscoreGrade: null,
            additives: null,
        });
        const view = buildPreviewProductPageView(chrome, food, { score: null });
        const html = renderProductBody(view);
        expect(html).not.toContain("fd-product-score");
        expect(html).not.toContain("Why this score");
    });

    test("allergen member gets an Avoid card", () => {
        const food = scoredFood({
            allergensTags: ["en:peanuts"],
        });
        const cards = previewMemberCards(food, members);
        const sam = cards.find((c) => c.id === "u2");
        expect(sam?.verdict).toBe("avoid");
        const html = renderProductScoreSection(
            food,
            buildProductScoreSection(food, cards)!,
        );
        expect(html).toContain('fd-item-row__value">Avoid<');
        expect(html).toContain("Contains peanut · allergy");
    });
});

describe("renderProductV2Page score integration", () => {
    test("packaged product page includes score between stock and nutrition", () => {
        const food = scoredFood();
        const section = buildProductScoreSection(
            food,
            previewMemberCards(food, [members[0]!]),
        )!;
        const html = renderProductV2Page(
            buildPreviewProductPageView(chrome, food, {
                barcodes: ["5201054017463"],
                stock: [{ locationName: "Fridge", quantityLabel: "2" }],
                score: section,
            }),
        );
        const scoreAt = html.indexOf("fd-product-score");
        const nutritionAt = html.indexOf('aria-label="Nutrition"');
        expect(scoreAt).toBeGreaterThan(-1);
        expect(nutritionAt).toBeGreaterThan(scoreAt);
    });
});

describe("the score section is the api's", () => {
    const apiScore = {
        score: 61,
        label: "middling",
        breakdown: [],
        parts_used: 4,
        parts_total: 4,
        missing: [],
        preset: "planet",
        preset_label: "Planet",
        checks: [
            {
                user_id: "u2",
                name: "Sam",
                verdict: "careful" as const,
                short_reason: "May contain peanut",
                reasons: [],
            },
        ],
    } as unknown as Parameters<typeof productScoreSectionOf>[0];

    test("the number, the weights name and the member rows are copied from the api's answer", () => {
        // A, NOVA 1 would score 96 on Balanced: the page shows the api's 61.
        const food = scoredFood();
        const section = productScoreSectionOf(apiScore);
        expect(section).toMatchObject({
            score: 61,
            partsUsed: 4,
            partsTotal: 4,
            presetLabel: "Planet",
        });
        const html = renderProductScoreSection(food, section);
        expect(html).toContain('fd-score-card__num" aria-hidden="true">61<');
        expect(html).toContain("Your weights: Planet");
        expect(html).toContain("May contain peanut");
        expect(html).toContain('fd-item-row__value">Careful<');
    });

    test("how many parts the api scored on is drawn as it said, whatever the quality holds", () => {
        // All four parts have data here; the api says it used two.
        const food = scoredFood();
        const html = renderProductScoreSection(
            food,
            productScoreSectionOf({
                ...apiScore,
                parts_used: 2,
                parts_total: 4,
            } as never),
        );
        expect(html).toContain("Scored on 2 of 4");
        expect(html).not.toContain("Your weights");
    });
});

describe("the breakdown's words", () => {
    test("each NOVA group is named as the app words it", () => {
        const words = ([1, 2, 3, 4] as const).map((novaGroup) =>
            breakdown({ novaGroup }).find((r) => r.startsWith("Processing")),
        );
        expect(words).toEqual([
            "Processing: NOVA 1 · unprocessed",
            "Processing: NOVA 2 · processed culinary",
            "Processing: NOVA 3 · processed",
            "Processing: NOVA 4 · ultra-processed",
        ]);
    });

    test("additives read None, a count, or a count with the high-risk ones", () => {
        const additives = (list: FoodQuality["additives"]) =>
            breakdown({ additives: list }).find((r) =>
                r.startsWith("Additives"),
            );
        expect(additives([])).toBe("Additives: None");
        expect(
            additives([
                { tag: "en:e330", risk: "none" },
                { tag: "en:e150d", risk: "moderate" },
            ]),
        ).toBe("Additives: 2 additive(s)");
        expect(
            additives([
                { tag: "en:e330", risk: "none" },
                { tag: "en:e250", risk: "high" },
                { tag: "en:e621", risk: "high" },
            ]),
        ).toBe("Additives: 3 additive(s), 2 high risk");
    });

    test("the Green-Score reads its grade, and A+ for the best", () => {
        const green = (ecoscoreGrade: FoodQuality["ecoscoreGrade"]) =>
            breakdown({ ecoscoreGrade }).find((r) =>
                r.startsWith("Green-Score"),
            );
        expect(green("a-plus")).toBe("Green-Score: A+");
        expect(green("b")).toBe("Green-Score: B");
        expect(green("f")).toBe("Green-Score: F");
    });

    test("the Nutri-Score reads its grade in capitals", () => {
        const nutri = breakdown({ nutriscoreGrade: "c" }).find((r) =>
            r.startsWith("Nutri-Score"),
        );
        expect(nutri).toBe("Nutri-Score: C");
    });
});

describe("the sugar and saturated fat levels", () => {
    const sugar = (sugarG: number, off?: Record<string, string>) =>
        breakdown(
            {},
            { sugarG, ...(off ? { offNutrientLevels: off } : {}) },
        ).find((r) => r.startsWith("Sugar"));
    const satFat = (saturatedFatG: number, off?: Record<string, string>) =>
        breakdown(
            {},
            { saturatedFatG, ...(off ? { offNutrientLevels: off } : {}) },
        ).find((r) => r.startsWith("Saturated fat"));

    test("sugar is low to 5 g, moderate to 22.5 g and high above, per 100 g", () => {
        expect(sugar(5)).toBe("Sugar: 5 g · low");
        expect(sugar(5.1)).toBe("Sugar: 5.1 g · moderate");
        expect(sugar(22.5)).toBe("Sugar: 22.5 g · moderate");
        expect(sugar(22.6)).toBe("Sugar: 22.6 g · high");
    });

    test("saturated fat is low to 1.5 g, moderate to 5 g and high above, per 100 g", () => {
        expect(satFat(1.5)).toBe("Saturated fat: 1.5 g · low");
        expect(satFat(1.6)).toBe("Saturated fat: 1.6 g · moderate");
        expect(satFat(5)).toBe("Saturated fat: 5 g · moderate");
        expect(satFat(5.1)).toBe("Saturated fat: 5.1 g · high");
    });

    test("Open Food Facts' own level wins over the bands, and one that is not a level is ignored", () => {
        // 30 g of sugar is high by the bands; the product says moderate.
        expect(sugar(30, { sugars: "moderate" })).toBe(
            "Sugar: 30 g · moderate",
        );
        // 0.5 g of saturated fat is low by the bands; the product says high.
        expect(satFat(0.5, { "saturated-fat": "high" })).toBe(
            "Saturated fat: 0.5 g · high",
        );
        // A level for the other nutrient changes nothing here.
        expect(sugar(30, { "saturated-fat": "low" })).toBe(
            "Sugar: 30 g · high",
        );
        // A word that is not low, moderate or high falls back to the bands.
        expect(sugar(3, { sugars: "unknown" })).toBe("Sugar: 3 g · low");
        expect(satFat(9, { "saturated-fat": "" })).toBe(
            "Saturated fat: 9 g · high",
        );
    });

    test("no amount and no level draws no row", () => {
        const rows = breakdown({}, { sugarG: null, saturatedFatG: null });
        expect(rows.some((r) => r.startsWith("Sugar"))).toBe(false);
        expect(rows.some((r) => r.startsWith("Saturated fat"))).toBe(false);
    });
});

describe("the score rows of a food whose numbers are one serving's", () => {
    // `newFood` makes only the columns; the marks come from the api's row.
    const perServing = (food: ReturnType<typeof scoredFood>) => ({
        ...food,
        quickLogged: true,
        perServing: true,
    });
    const api = (infoRows: unknown[]) =>
        productScoreSectionOf({
            score: 61,
            label: "middling",
            breakdown: [],
            parts_used: 3,
            parts_total: 4,
            missing: ["environment"],
            preset: "balanced",
            preset_label: "Balanced",
            info_rows: infoRows,
            checks: [],
        } as unknown as Parameters<typeof productScoreSectionOf>[0]);
    const rowsFor = (food: ReturnType<typeof scoredFood>, section = api([])) =>
        rowsOf(renderProductScoreSection(food, section));

    test("a sugar and a saturated fat of one serving are claimed against no per 100 g band", () => {
        // 12 g of sugar in one serving: by the bands of 100 g it would read
        // "moderate"; the api sent no figure and no level, so there is no row.
        const rows = rowsFor(
            perServing(scoredFood({}, { sugarG: 12, saturatedFatG: 7 })),
            api([
                { kind: "sugars", per_100g: null, level: null, status: "good" },
                {
                    kind: "saturated-fat",
                    per_100g: null,
                    level: null,
                    status: "good",
                },
            ]),
        );
        expect(rows.some((r) => r.startsWith("Sugar"))).toBe(false);
        expect(rows.some((r) => r.startsWith("Saturated fat"))).toBe(false);
        // The other parts the api scored on are still listed.
        expect(rows).toContain("Nutri-Score: A");
    });

    test("not even Open Food Facts' own level on the food is drawn for it", () => {
        const rows = rowsFor(
            perServing(
                scoredFood(
                    {},
                    { sugarG: 30, offNutrientLevels: { sugars: "high" } },
                ),
            ),
        );
        expect(rows.some((r) => r.startsWith("Sugar"))).toBe(false);
    });

    test("a figure and level the api does send for it are drawn as it said", () => {
        const rows = rowsFor(
            perServing(scoredFood({}, { sugarG: 12 })),
            api([
                { kind: "sugars", per_100g: 4, level: "low", status: "good" },
            ]),
        );
        expect(rows).toContain("Sugar: 4 g · low");
    });

    test("any other food still reads its sugar and saturated fat against the bands", () => {
        const plain = scoredFood({}, { sugarG: 12, saturatedFatG: 7 });
        const rows = rowsFor(plain, api([]));
        expect(rows).toContain("Sugar: 12 g · moderate");
        expect(rows).toContain("Saturated fat: 7 g · high");
        // The mark alone, without one serving's numbers in use, changes nothing.
        const marked = {
            ...scoredFood({}, { sugarG: 12, saturatedFatG: 7 }),
            quickLogged: true,
        };
        expect(rowsFor(marked, api([]))).toEqual(rows);
    });
});

describe("what each member is told", () => {
    const sam = (over: Record<string, unknown> = {}) => ({
        id: "u2",
        name: "Sam",
        allergens: ["peanut"] as const,
        dislikes: [],
        ...over,
    });

    test("a warning reads Careful, a block Avoid and nothing Good", () => {
        const may = scoredFood({ tracesTags: ["en:peanuts"] });
        const careful = previewMemberCards(may, [sam()])[0]!;
        expect(careful.verdict).toBe("careful");
        expect(
            renderProductScoreSection(
                may,
                buildProductScoreSection(may, [careful])!,
            ),
        ).toContain('fd-item-row__value">Careful<');
        // The same trace with the may-contain warning off says nothing.
        expect(
            previewMemberCards(may, [sam({ warnTraces: false })])[0]!.verdict,
        ).toBe("good");
        const contains = scoredFood({ allergensTags: ["en:peanuts"] });
        expect(previewMemberCards(contains, [sam()])[0]!.verdict).toBe("avoid");
        expect(previewMemberCards(scoredFood(), [sam()])[0]!.verdict).toBe(
            "good",
        );
    });

    test("a wheat allergy on a food that lists only gluten is a warning, not a block", () => {
        const wheat = sam({ allergens: ["wheat"] as const });
        const glutenOnly = scoredFood(
            { allergensTags: ["en:gluten"] },
            { allergens: ["wheat"] },
        );
        const card = previewMemberCards(glutenOnly, [wheat])[0]!;
        expect(card.verdict).toBe("careful");
        expect(card.reason).toBe("Possible wheat (contains gluten)");
        // When the product itself names wheat, or only the household did, it blocks.
        const named = scoredFood(
            { allergensTags: ["en:gluten", "en:wheat"] },
            { allergens: ["wheat"] },
        );
        expect(previewMemberCards(named, [wheat])[0]!.verdict).toBe("avoid");
        const byHousehold = scoredFood({}, { allergens: ["wheat"] });
        expect(previewMemberCards(byHousehold, [wheat])[0]!.verdict).toBe(
            "avoid",
        );
    });
});

describe("the viewer's weights and switches on the product screen", () => {
    test("warn on may contain off drops the trace line, on keeps it", () => {
        const food = scoredFood({ tracesTags: ["en:peanuts"] });
        const allergic = {
            id: "u2",
            name: "Sam",
            allergens: ["peanut"] as const,
            dislikes: [],
        };
        const on = previewMemberCards(food, [allergic])[0]!;
        const off = previewMemberCards(food, [
            { ...allergic, warnTraces: false },
        ])[0]!;
        expect(on.reason).toBe("May contain peanut");
        expect(off.reason).toBe("");
    });
});
