import { expect, test } from "bun:test";
import { type Food } from "../view/lib/foods.js";
import type { Notice } from "../view/lib/notices.js";
import { NOTICE_CODES } from "../view/lib/notices.js";
import {
    recipeIngredientGaps,
    type RecipeIngredient,
    type RecipeGapNutrient,
} from "../view/lib/recipes.js";
import { HELP_IDS } from "../web/pages/v2/settings-help.js";
import {
    NOTICE_COPY,
    formatMissingNutrientList,
    noticeDismissLabel,
    noticeSentence,
} from "./notices.js";
import { NOTICE_SEVERITY } from "../view/lib/notices.js";

const HH = "household-1";

function noticeFromGap(
    recipeId: string,
    ing: RecipeIngredient,
    food: Food | undefined,
    gapIndex: number,
): Notice {
    const gaps = recipeIngredientGaps(ing, food);
    const gap = gaps[gapIndex];
    if (!gap) throw new Error("missing gap");
    const code = `recipe.${gap.reason}` as Notice["code"];
    const related = gap.usualProduct
        ? [
              {
                  kind: "food" as const,
                  id: gap.usualProduct.id,
                  name: gap.usualProduct.name,
              },
          ]
        : [];
    const params: Record<string, string | number | string[]> = {
        name: gap.displayName,
    };
    if (gap.foodId != null) params.foodId = gap.foodId;
    if (gap.missingNutrients.length > 0) {
        params.missing = [...gap.missingNutrients];
    }
    return {
        code,
        severity: "warn",
        subject: {
            kind: "recipe_ingredient",
            id: gap.ingredientId,
            recipeId,
        },
        related,
        params,
    };
}

test("NOTICE_COPY is complete and well-formed", () => {
    const keys = Object.keys(NOTICE_COPY).sort();
    expect(keys).toEqual([...NOTICE_CODES].sort());
    for (const code of NOTICE_CODES) {
        const entry = NOTICE_COPY[code];
        expect(entry.badge.length).toBeGreaterThan(0);
        expect(typeof entry.sentence).toBe("function");
        expect(HELP_IDS).toContain(entry.help);
        if (entry.dismissible) {
            // A block is never dismissed; suggestions and the two warnings
            // that come with a one-tap action may be.
            expect(NOTICE_SEVERITY[code]).not.toBe("block");
            expect(noticeDismissLabel(code).length).toBeGreaterThan(0);
            if (entry.dismissPair) {
                expect(entry.dismissible).toBe(true);
            }
        } else {
            expect(entry.dismissible).toBe(false);
        }
    }
});
test("fridge.expired badge copy is pinned", () => {
    expect(NOTICE_COPY["fridge.expired"].badge).toBe("Expired");
});
test("literal string pins for no_nutrition with usual product", () => {
    const notice: Notice = {
        code: "recipe.no_nutrition",
        severity: "warn",
        subject: {
            kind: "recipe_ingredient",
            id: "i1",
            recipeId: "r1",
        },
        related: [
            {
                kind: "food",
                id: "p1",
                name: "Store Half and Half",
            },
        ],
        params: { name: "Half and half", foodId: "f-plain" },
    };
    expect(noticeSentence(notice)).toBe(
        "Half and half: no nutrition — its usual product, Store Half and Half, has none either",
    );
});

test("formatMissingNutrientList matches 1, 2, 3+ nutrients", () => {
    const one: RecipeGapNutrient[] = ["protein_g"];
    const two: RecipeGapNutrient[] = ["protein_g", "fat_g"];
    const three: RecipeGapNutrient[] = ["calories", "protein_g", "fat_g"];
    expect(formatMissingNutrientList(one)).toBe("protein");
    expect(formatMissingNutrientList(two)).toBe("protein and fat");
    expect(formatMissingNutrientList(three)).toBe("calories, protein and fat");
    expect(formatMissingNutrientList([])).toBe("");
});
