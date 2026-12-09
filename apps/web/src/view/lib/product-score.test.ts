import { describe, expect, test } from "bun:test";
import { readdir } from "node:fs/promises";
import { join } from "node:path";
import {
    DEFAULT_SCORE_PRESET,
    nutrientLevel,
    productInfoRows,
    resolveWeights,
    SCORE_PRESETS,
    scoreProduct,
    validateScoreChoice,
    type ScoreQuality,
    type ScoreWeights,
} from "./product-score.js";

const FIXTURE_DIR = join(import.meta.dir, "__fixtures__/off");

test("nutrientLevel prefers OFF band for the kind", () => {
    expect(
        nutrientLevel("sugars", 30, {
            sugars: "moderate",
            "saturated-fat": "low",
        }),
    ).toBe("moderate");
    expect(
        nutrientLevel("saturated-fat", 0.5, { "saturated-fat": "high" }),
    ).toBe("high");
});

test("nutrientLevel derives sugars from per 100 g when OFF is absent", () => {
    expect(nutrientLevel("sugars", 5, null)).toBe("low");
    expect(nutrientLevel("sugars", 5.1, null)).toBe("moderate");
    expect(nutrientLevel("sugars", 22.5, null)).toBe("moderate");
    expect(nutrientLevel("sugars", 22.6, null)).toBe("high");
    expect(nutrientLevel("sugars", null, null)).toBeNull();
});

test("nutrientLevel derives saturated fat from per 100 g when OFF is absent", () => {
    expect(nutrientLevel("saturated-fat", 1.5, null)).toBe("low");
    expect(nutrientLevel("saturated-fat", 1.6, null)).toBe("moderate");
    expect(nutrientLevel("saturated-fat", 5, null)).toBe("moderate");
    expect(nutrientLevel("saturated-fat", 5.1, null)).toBe("high");
    expect(nutrientLevel("saturated-fat", null, null)).toBeNull();
});

test("nutrientLevel ignores invalid OFF values", () => {
    expect(nutrientLevel("sugars", 3, { sugars: "unknown" })).toBe("low");
});

test("productInfoRows returns sugar and saturated fat levels", () => {
    const rows = productInfoRows({
        sugarG: 56.3,
        saturatedFatG: 10.6,
        offNutrientLevels: {
            sugars: "high",
            "saturated-fat": "high",
        },
    });
    expect(rows).toEqual([
        { kind: "sugars", per100g: 56.3, level: "high" },
        { kind: "saturated-fat", per100g: 10.6, level: "high" },
    ]);
});

test("scoreProduct maps nutrition, NOVA, ecoscore a-plus and f", () => {
    const full: ScoreQuality = {
        nutriscoreGrade: "a",
        novaGroup: 1,
        ecoscoreGrade: "a-plus",
        additives: [],
    };
    const s = scoreProduct(full, SCORE_PRESETS.balanced);
    expect(s.score).toBe(100);
    expect(s.label).toBe("good");
    expect(s.partsUsed).toBe(4);
    expect(s.missing).toEqual([]);

    const fGrade: ScoreQuality = {
        ...full,
        ecoscoreGrade: "f",
        nutriscoreGrade: "e",
        novaGroup: 4,
    };
    const poor = scoreProduct(fGrade, SCORE_PRESETS.balanced);
    expect(poor.label).toBe("poor");
    const env = poor.breakdown.find((b) => b.part === "environment");
    expect(env?.value).toBe(0);
});

test("scoreProduct ignores negative, NaN and infinite custom weights", () => {
    const onlyNutrition: ScoreQuality = {
        nutriscoreGrade: "c",
        novaGroup: null,
        ecoscoreGrade: null,
        additives: null,
    };
    const negative = scoreProduct(onlyNutrition, {
        nutrition: 40,
        processing: 25,
        additives: 20,
        environment: -10,
    });
    expect(negative.label).toBe("not_enough_data");
    expect(negative.score).toBeNull();

    const nan = scoreProduct(
        {
            nutriscoreGrade: "a",
            novaGroup: 4,
            ecoscoreGrade: null,
            additives: null,
        },
        { nutrition: NaN, processing: 10, additives: 100, environment: 100 },
    );
    expect(nan.label).toBe("not_enough_data");

    const full: ScoreQuality = {
        nutriscoreGrade: "a",
        novaGroup: 1,
        ecoscoreGrade: "a-plus",
        additives: [],
    };
    const infinite = scoreProduct(full, {
        nutrition: Infinity,
        processing: Infinity,
        additives: 0,
        environment: 0,
    });
    expect(infinite.label).toBe("not_enough_data");
    expect(infinite.score).toBeNull();

    const allBad = scoreProduct(full, {
        nutrition: -1,
        processing: NaN,
        additives: 0,
        environment: -Infinity,
    });
    expect(allBad.label).toBe("not_enough_data");
});

test("scoreProduct rescales when one part is missing", () => {
    const q: ScoreQuality = {
        nutriscoreGrade: "b",
        novaGroup: 1,
        ecoscoreGrade: null,
        additives: [],
    };
    const s = scoreProduct(q, SCORE_PRESETS.balanced);
    expect(s.missing).toEqual(["environment"]);
    expect(s.partsUsed).toBe(3);
    expect(s.score).toBe(88);
    expect(s.label).toBe("good");
});

test("scoreProduct is not_enough_data below minimum known weight", () => {
    const q: ScoreQuality = {
        nutriscoreGrade: "a",
        novaGroup: null,
        ecoscoreGrade: null,
        additives: null,
    };
    const s = scoreProduct(q, SCORE_PRESETS.balanced);
    expect(s.score).toBeNull();
    expect(s.label).toBe("not_enough_data");
    expect(s.partsUsed).toBe(1);
});

test("scoreProduct caps additives when any high-risk additive is present", () => {
    const q: ScoreQuality = {
        nutriscoreGrade: "a",
        novaGroup: 1,
        ecoscoreGrade: "a",
        additives: [
            { tag: "en:e338", risk: "high" },
            { tag: "en:e450", risk: "high" },
        ],
    };
    const entry = scoreProduct(q, SCORE_PRESETS.balanced).breakdown.find(
        (b) => b.part === "additives",
    );
    expect(entry?.value).toBe(40);
});

test("scoreProduct with all zero weights is not_enough_data", () => {
    const q: ScoreQuality = {
        nutriscoreGrade: "a",
        novaGroup: 1,
        ecoscoreGrade: "a",
        additives: [],
    };
    const w: ScoreWeights = {
        nutrition: 0,
        processing: 0,
        additives: 0,
        environment: 0,
    };
    const s = scoreProduct(q, w);
    expect(s.label).toBe("not_enough_data");
});

test("each preset produces a numeric score for complete quality", () => {
    const q: ScoreQuality = {
        nutriscoreGrade: "c",
        novaGroup: 2,
        ecoscoreGrade: "c",
        additives: [{ tag: "en:e160c", risk: "none" }],
    };
    for (const preset of Object.keys(
        SCORE_PRESETS,
    ) as (keyof typeof SCORE_PRESETS)[]) {
        const s = scoreProduct(q, SCORE_PRESETS[preset]);
        expect(s.score).not.toBeNull();
    }
});

test("custom weights rescale like any other weight map", () => {
    const q: ScoreQuality = {
        nutriscoreGrade: "d",
        novaGroup: 3,
        ecoscoreGrade: "d",
        additives: [],
    };
    const custom: ScoreWeights = {
        nutrition: 10,
        processing: 10,
        additives: 10,
        environment: 70,
    };
    const s = scoreProduct(q, custom);
    expect(s.score).toBe(37);
});

test("DEFAULT_SCORE_PRESET is balanced", () => {
    expect(DEFAULT_SCORE_PRESET).toBe("balanced");
});

describe("OFF fixture scores (balanced preset)", () => {
    test("at least eight fixtures are present", async () => {
        const names = (await readdir(FIXTURE_DIR)).filter((f) =>
            f.endsWith(".json"),
        );
        expect(names.length).toBeGreaterThanOrEqual(8);
    });
});

describe("resolveWeights", () => {
    const CUSTOM: ScoreWeights = {
        nutrition: 10,
        processing: 10,
        additives: 10,
        environment: 70,
    };
    const planetDefault = { preset: "planet", weights: null } as const;

    test("a member's own preset wins over the household default", () => {
        expect(
            resolveWeights(
                { preset: "health_first", weights: null },
                planetDefault,
            ),
        ).toEqual(SCORE_PRESETS.health_first);
    });

    test("a member's custom weights win and score differently from the default", () => {
        const quality: ScoreQuality = {
            nutriscoreGrade: "a",
            novaGroup: 4,
            ecoscoreGrade: "e",
            additives: [],
        };
        const own = resolveWeights(
            { preset: "custom", weights: CUSTOM },
            planetDefault,
        );
        expect(own).toEqual(CUSTOM);
        const mine = scoreProduct(quality, own);
        const theirs = scoreProduct(
            quality,
            resolveWeights(null, planetDefault),
        );
        expect(mine.score).not.toBe(theirs.score);
    });

    test("a member without settings uses the household default", () => {
        expect(resolveWeights(null, planetDefault)).toEqual(
            SCORE_PRESETS.planet,
        );
        expect(
            resolveWeights(null, { preset: "custom", weights: CUSTOM }),
        ).toEqual(CUSTOM);
    });

    test("no member settings and no household default is Balanced", () => {
        expect(resolveWeights(null, null)).toEqual(SCORE_PRESETS.balanced);
    });

    test("a custom choice with unusable weights falls through to the next level", () => {
        expect(
            resolveWeights({ preset: "custom", weights: null }, planetDefault),
        ).toEqual(SCORE_PRESETS.planet);
        expect(
            resolveWeights({ preset: "custom", weights: null }, null),
        ).toEqual(SCORE_PRESETS.balanced);
    });

    test("a preset choice ignores stored weights", () => {
        expect(
            resolveWeights({ preset: "planet", weights: CUSTOM }, null),
        ).toEqual(SCORE_PRESETS.planet);
    });
});

describe("validateScoreChoice", () => {
    const ok = {
        nutrition: 30,
        processing: 30,
        additives: 20,
        environment: 20,
    };

    test("accepts a preset and custom weights within bounds", () => {
        expect(
            validateScoreChoice({ preset: "balanced", weights: null }),
        ).toEqual({
            ok: true,
            value: { preset: "balanced", weights: null },
        });
        expect(validateScoreChoice({ preset: "custom", weights: ok })).toEqual({
            ok: true,
            value: { preset: "custom", weights: ok },
        });
    });

    test("rejects custom weights that sum to 0", () => {
        const res = validateScoreChoice({
            preset: "custom",
            weights: {
                nutrition: 0,
                processing: 0,
                additives: 0,
                environment: 0,
            },
        });
        expect(res.ok).toBe(false);
        if (!res.ok) expect(res.error).toMatch(/at least one/i);
    });

    test("rejects custom without weights, unknown presets and out-of-range weights", () => {
        expect(
            validateScoreChoice({ preset: "custom", weights: null }).ok,
        ).toBe(false);
        expect(validateScoreChoice({ preset: "keto", weights: null }).ok).toBe(
            false,
        );
        for (const bad of [
            -1,
            101,
            1.5,
            Number.NaN,
            Number.POSITIVE_INFINITY,
        ]) {
            expect(
                validateScoreChoice({
                    preset: "custom",
                    weights: { ...ok, nutrition: bad },
                }).ok,
            ).toBe(false);
        }
    });

    test("a preset choice drops any weights sent with it", () => {
        expect(validateScoreChoice({ preset: "planet", weights: ok })).toEqual({
            ok: true,
            value: { preset: "planet", weights: null },
        });
    });
});
