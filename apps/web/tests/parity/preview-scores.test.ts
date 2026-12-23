// The app preview states its scores by hand: the full yogurt's 96 (the default
// of `buildProductScoreSection`), the processing-only 100 and the partial trail
// mix's 43. The api's golden (`apps/api/tests/fixtures/product_scores.json`,
// written by the api's tests from its own answers) holds the same foods by id
// with their quality and the score the api gives for each set of weights. These
// tests only compare: none of them works out a score.
import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import type { Food } from "../../src/view/lib/foods.js";
import { buildProductScoreSection } from "../../src/web/pages/v2/product-score.js";
import { SCORE_PRESETS } from "../../src/web/pages/v2/settings-score.js";
import { REPO } from "./golden-files.js";

type Quality = {
    nutriscore_grade: string | null;
    nova_group: number | null;
    ecoscore_grade: string | null;
    additives_tags: string[] | null;
};
type Golden = {
    weights: Record<string, Record<string, number>>;
    foods: { id: string; name: string; quality: Quality | null }[];
    scores: Record<string, Record<string, { score: number | null }>>;
};

const golden = JSON.parse(
    readFileSync(
        join(REPO, "apps", "api", "tests", "fixtures", "product_scores.json"),
        "utf8",
    ),
) as Golden;

const SOURCE = readFileSync(
    join(REPO, "apps", "web", "scripts", "app-preview.ts"),
    "utf8",
);

/** The text of the call or object literal that opens at `from`, to its match. */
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

/** The object literal that opens at `from`, read as a value. */
function literalAt(text: string, from: number): Record<string, unknown> {
    if (from < 0 || text[from] !== "{") {
        throw new Error("an object literal is missing from the app preview");
    }
    return new Function(`return (${balanced(text, from)})`)() as Record<
        string,
        unknown
    >;
}

/** The object literal in `text` that follows `marker`. */
function literalAfter(text: string, marker: string): Record<string, unknown> {
    const at = text.indexOf(marker);
    if (at < 0) throw new Error(`${marker} is not in the app preview`);
    return literalAt(text, text.indexOf("{", at + marker.length));
}

type Shown = {
    nutriscoreGrade: string | null;
    novaGroup: number | null;
    ecoscoreGrade: string | null;
    additives: ({ tag: string } | string)[] | null;
};

/** Each `f-product-*` food the preview draws, as `food("f-product-…", …)` spells it. */
function previewFoods(): Map<
    string,
    { quality: Quality | null; call: string }
> {
    const out = new Map<string, { quality: Quality | null; call: string }>();
    for (const m of SOURCE.matchAll(/\bfood\(\s*"(f-product-[a-z-]+)"/g)) {
        const call = balanced(SOURCE, m.index! + m[0].indexOf("("));
        if (!call.includes("offQuality:")) {
            out.set(m[1]!, { quality: null, call });
            continue;
        }
        const shown = literalAfter(call, "offQuality:") as unknown as Shown;
        out.set(m[1]!, {
            call,
            quality: {
                nutriscore_grade: shown.nutriscoreGrade,
                nova_group: shown.novaGroup,
                ecoscore_grade: shown.ecoscoreGrade,
                additives_tags:
                    shown.additives?.map((a) =>
                        typeof a === "string" ? a : a.tag,
                    ) ?? null,
            },
        });
    }
    return out;
}

describe("the app preview's scores are the api's", () => {
    const foods = previewFoods();

    test("every product the preview draws is in the golden, with the same quality", () => {
        expect([...foods.keys()].sort()).toEqual([
            "f-product-full",
            "f-product-none",
            "f-product-partial",
            "f-product-serving",
        ]);
        const known = new Map(golden.foods.map((f) => [f.id, f.quality]));
        for (const [id, { quality }] of foods) {
            expect(known.has(id)).toBe(true);
            expect(known.get(id)).toEqual(quality);
        }
    });

    test("the yogurt the preview draws with no stated score shows the api's Balanced score", () => {
        const full = foods.get("f-product-full")!;
        const section = buildProductScoreSection(
            { offQuality: full.quality } as unknown as Food,
            [],
        );
        expect(section?.score).toBe(
            golden.scores["f-product-full"]!.balanced!.score,
        );
        expect(section?.presetLabel).toBe("Balanced");
    });

    test("the processing-only yogurt states the api's score for those weights", () => {
        const stated = literalAfter(SOURCE, "previewProductFull(chrome,");
        expect(stated.presetLabel).toBe("Custom");
        expect(stated.score).toBe(
            golden.scores["f-product-full"]!["custom-processing-only"]!.score,
        );
        // Those weights are the ones the golden names, nothing else.
        expect(golden.weights["custom-processing-only"]).toEqual({
            nutrition: 0,
            processing: 100,
            additives: 0,
            environment: 0,
        });
    });

    test("the partial trail mix states the api's Balanced score and how many parts it rests on", () => {
        const at = SOURCE.indexOf('"product-partial"');
        expect(at).toBeGreaterThan(-1);
        const callAt = SOURCE.indexOf("buildProductScoreSection(", at);
        const call = balanced(
            SOURCE,
            callAt + "buildProductScoreSection".length,
        );
        const stated = literalAt(call, call.search(/\{\s*score:/));
        expect(stated.score).toBe(
            golden.scores["f-product-partial"]!.balanced!.score,
        );
        // Nutri-Score and NOVA are the two parts with data.
        const quality = foods.get("f-product-partial")!.quality!;
        const known = [
            quality.nutriscore_grade,
            quality.nova_group,
            quality.ecoscore_grade,
            quality.additives_tags,
        ].filter((part) => part != null).length;
        expect(stated.partsUsed).toBe(known);
    });

    test("the presets the settings pages offer are the weights the api scored with", () => {
        const presets = Object.fromEntries(
            Object.entries(golden.weights).filter(
                ([name]) => !name.startsWith("custom-"),
            ),
        );
        expect(SCORE_PRESETS).toEqual(presets as never);
    });
});
