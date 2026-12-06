import type { EffectiveFood, Food } from "./foods.js";
import { foodDisplayName, possibleDuplicates } from "./foods.js";
import type { Notice } from "./notices.js";
import { NOTICE_SEVERITY } from "./notices.js";
import { type Recipe, type RecipeIngredient } from "./recipes.js";
import type { FridgeItem } from "./fridge.js";
export type RecipesListPrefetch = {
    recipes: Recipe[];
    allIngredients: RecipeIngredient[];
    fridgeItems: FridgeItem[];
    foodsById: ReadonlyMap<string, EffectiveFood>;
};
export function possibleDuplicateNoticesByFoodId(
    notices: readonly Notice[],
): Map<string, Notice[]> {
    const map = new Map<string, Notice[]>();
    for (const notice of notices) {
        if (notice.code !== "food.possible_duplicate") continue;
        if (notice.subject.kind !== "food") continue;
        const rel = notice.related.find((r) => r.kind === "food");
        if (!rel) continue;
        for (const id of [notice.subject.id, rel.id]) {
            const list = map.get(id) ?? [];
            list.push(notice);
            map.set(id, list);
        }
    }
    return map;
}

export function possibleDuplicateNotices(
    foods: readonly Food[],
    aliases: ReadonlyMap<string, string[]>,
    barcodedIds: ReadonlySet<string>,
    dismissed: ReadonlySet<string>,
    refCounts: ReadonlyMap<string, number> = new Map(),
): Notice[] {
    const pairs = possibleDuplicates(
        foods,
        aliases,
        barcodedIds,
        dismissed,
        refCounts,
    );
    return pairs.map(({ subject, related, rule }) => ({
        code: "food.possible_duplicate",
        severity: NOTICE_SEVERITY["food.possible_duplicate"],
        subject: { kind: "food", id: subject.id },
        related: [
            { kind: "food", id: related.id, name: foodDisplayName(related) },
        ],
        params: { rule, name: foodDisplayName(subject), foodId: subject.id },
    }));
}
