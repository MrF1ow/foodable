// The web still works product scores out itself. These tests run its code over the
// foods and weightings of the api's golden (`apps/api/tests/fixtures/product_scores.json`,
// written by the api's tests, `tests/domains/views/test_routes.py`, from its own
// answers) and expect the api's score and label, so the two stay equal until the
// web only draws what the api says.
import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { additiveRisk } from "../../src/view/lib/additive-risk.js";
import type { FoodResult } from "../../src/view/lib/food-result.js";
import type { Food } from "../../src/view/lib/foods.js";
import {
    SCORE_PRESETS,
    resolveWeights,
    scoreProduct,
    type ScoreChoice,
    type ScorePresetId,
    type ScoreQuality,
    type ScoreWeights,
} from "../../src/view/lib/product-score.js";
import {
    foodDisplayScore,
    offHitDisplayScore,
} from "../../src/view/lib/product-screen.js";
import { REPO } from "./golden-files.js";

type Quality = {
    nutriscore_grade: ScoreQuality["nutriscoreGrade"];
    nova_group: ScoreQuality["novaGroup"];
    ecoscore_grade: ScoreQuality["ecoscoreGrade"];
    additives_tags: string[] | null;
};
type Badge = { score: number | null; label: string };
type Golden = {
    weights: Record<string, ScoreWeights>;
    foods: { id: string; name: string; quality: Quality | null }[];
    scores: Record<string, Record<string, Badge>>;
};

const PATH = join(
    REPO,
    "apps",
    "api",
    "tests",
    "fixtures",
    "product_scores.json",
);
const read = (): Golden => JSON.parse(readFileSync(PATH, "utf8")) as Golden;
const golden = read();

const NOT_ENOUGH: Badge = { score: null, label: "not_enough_data" };

/** What the web's score code answers for a food's quality, as a badge. */
function webBadge(quality: Quality | null, weights: ScoreWeights): Badge {
    if (quality == null) return NOT_ENOUGH;
    return scoreProduct(
        {
            nutriscoreGrade: quality.nutriscore_grade,
            novaGroup: quality.nova_group,
            ecoscoreGrade: quality.ecoscore_grade,
            additives:
                quality.additives_tags?.map((tag) => ({
                    tag,
                    risk: additiveRisk(tag),
                })) ?? null,
        },
        weights,
    );
}

/** The same quality on a food row, and on an Open Food Facts hit. */
function foodWith(quality: Quality | null): Food {
    return {
        offQuality:
            quality == null
                ? null
                : {
                      nutriscoreGrade: quality.nutriscore_grade,
                      novaGroup: quality.nova_group,
                      ecoscoreGrade: quality.ecoscore_grade,
                      additives:
                          quality.additives_tags?.map((tag) => ({
                              tag,
                              risk: additiveRisk(tag),
                          })) ?? null,
                      allergensTags: null,
                      tracesTags: null,
                      ingredientsAnalysisTags: null,
                      labelsTags: null,
                      fetchedAt: "2026-01-01T00:00:00.000Z",
                  },
    } as unknown as Food;
}

function hitWith(quality: Quality | null): FoodResult {
    return (quality == null
        ? {}
        : {
              quality: { ...quality, fetched_at: "2026-01-01T00:00:00.000Z" },
          }) as unknown as FoodResult;
}

/** The text of the call or object literal that opens at `from` (its first bracket
 *  to the matching one), skipping what quoted strings hold. */
function balanced(source: string, from: number): string {
    const open = source[from]!;
    const close = open === "(" ? ")" : "}";
    let depth = 0;
    for (let i = from; i < source.length; i++) {
        const ch = source[i]!;
        if (ch === '"') {
            i = source.indexOf('"', i + 1);
            while (source[i - 1] === "\\") i = source.indexOf('"', i + 1);
        } else if (ch === open) depth++;
        else if (ch === close && --depth === 0)
            return source.slice(from, i + 1);
    }
    throw new Error("an unclosed bracket in the app preview");
}

/** Each `f-product-*` food the app preview draws and the quality it draws it with
 *  (null for none), read from the preview's own source, as the golden spells it. */
function previewProducts(): Map<string, Quality | null> {
    const source = readFileSync(
        join(REPO, "apps", "web", "scripts", "app-preview.ts"),
        "utf8",
    );
    const out = new Map<string, Quality | null>();
    for (const m of source.matchAll(/\bfood\(\s*"(f-product-[a-z-]+)"/g)) {
        const call = balanced(source, m.index! + m[0].indexOf("("));
        const at = call.indexOf("offQuality:");
        if (at < 0) {
            out.set(m[1]!, null);
            continue;
        }
        const shown = new Function(
            `return (${balanced(call, call.indexOf("{", at))})`,
        )() as {
            nutriscoreGrade: Quality["nutriscore_grade"];
            novaGroup: Quality["nova_group"];
            ecoscoreGrade: Quality["ecoscore_grade"];
            additives: ({ tag: string } | string)[] | null;
        };
        out.set(m[1]!, {
            nutriscore_grade: shown.nutriscoreGrade,
            nova_group: shown.novaGroup,
            ecoscore_grade: shown.ecoscoreGrade,
            additives_tags:
                shown.additives?.map((a) =>
                    typeof a === "string" ? a : a.tag,
                ) ?? null,
        });
    }
    return out;
}

describe("the api's score golden", () => {
    test("covers every product the app preview draws, with the quality it draws", () => {
        const drawn = previewProducts();
        expect(drawn.size).toBeGreaterThanOrEqual(4);
        const known = new Map(golden.foods.map((f) => [f.id, f.quality]));
        for (const [id, quality] of drawn) {
            expect(known.has(id)).toBe(true);
            expect(known.get(id)).toEqual(quality);
        }
    });

    test("a person's weighting resolves to the weights the api scored with", () => {
        for (const [name, weights] of Object.entries(golden.weights)) {
            const choice: ScoreChoice =
                name in SCORE_PRESETS
                    ? { preset: name as ScorePresetId, weights: null }
                    : { preset: "custom", weights };
            expect(resolveWeights(choice, null)).toEqual(weights);
            // The household's default stands in for a person with no choice.
            expect(resolveWeights(null, choice)).toEqual(weights);
        }
        expect(resolveWeights(null, null)).toEqual(golden.weights.balanced!);
    });

    for (const food of golden.foods) {
        for (const [name, weights] of Object.entries(golden.weights)) {
            test(`${food.id} under ${name}: the web's score is the api's`, () => {
                const want = golden.scores[food.id]![name]!;
                expect(webBadge(food.quality, weights)).toMatchObject(want);
                // The two paths a page draws a badge from give the same number.
                expect(foodDisplayScore(foodWith(food.quality), weights)).toBe(
                    want.score,
                );
                expect(offHitDisplayScore(hitWith(food.quality), weights)).toBe(
                    want.score,
                );
            });
        }
    }
});
