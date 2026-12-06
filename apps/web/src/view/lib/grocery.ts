import { familyOf, type Food } from "./foods.js";
import type { GrocerySection, GroceryStore } from "./settings.js";
import {
    ALLERGEN_LABELS,
    type AllergenCode,
    type MemberAllergen,
} from "./rules.js";
import type { Notice } from "./notices.js";
import { NOTICE_SEVERITY } from "./notices.js";
import { noticeSentence, UNKNOWN_ALLERGEN_TEXT } from "../../copy/notices.js";
import type { FridgeItem } from "./fridge.js";

export const GROCERY_LINE_SOURCES = [
    "manual",
    "recipe",
    "restock",
    "notice",
    "plan",
] as const;
export type GroceryLineSource = (typeof GROCERY_LINE_SOURCES)[number];

export type GroceryKind = "food" | "supply";

export type GroceryQuantity = { amount: number; unit: string };
export type GroceryLine = {
    id: string;
    householdId: string;
    storeId: string;
    sectionId: string;
    kind: GroceryKind;
    displayName: string;
    quantity: GroceryQuantity;
    foodId: string | null;
    checked: boolean;
    source: GroceryLineSource;
    sourceFridgeItemId: string | null;
    note: string | null;
};

export type GrocerySnapshot = {
    stores: GroceryStore[];
    sections: GrocerySection[];
    lines: GroceryLine[];
};

/** A food's family and every catalog food in it: what "already on the list" matches on. */
export type GroceryFamily = { familyId: string; foodIds: readonly string[] };

/** The family of `food` among `catalog`, always including `food` itself. */
export function groceryFamilyOf(
    food: Pick<Food, "id" | "genericFoodId">,
    catalog: readonly Pick<Food, "id" | "genericFoodId">[],
): GroceryFamily {
    const familyId = familyOf(food);
    const foodIds = catalog
        .filter((candidate) => familyOf(candidate) === familyId)
        .map((candidate) => candidate.id);
    if (!foodIds.includes(food.id)) foodIds.push(food.id);
    return { familyId, foodIds };
}
export type GroceryAllergenMember = {
    displayName: string;
    userId?: string;
    allergens: MemberAllergen[];
};

export type GroceryAllergenWarning = {
    blocking: boolean;
    text: string;
};
function groceryLineFamily(
    line: Pick<GroceryLine, "foodId">,
    foodsById: ReadonlyMap<string, Pick<Food, "id" | "genericFoodId">>,
): string | null {
    if (!line.foodId) return null;
    const row = foodsById.get(line.foodId);
    return row ? familyOf(row) : line.foodId;
}

export function onGroceryList(
    item: Pick<FridgeItem, "foodId">,
    lines: readonly Pick<GroceryLine, "foodId" | "checked">[],
    foodsById: ReadonlyMap<string, Pick<Food, "id" | "genericFoodId">>,
): boolean {
    if (!item.foodId) return false;
    const row = foodsById.get(item.foodId);
    const itemFamily = row ? familyOf(row) : item.foodId;
    for (const line of lines) {
        if (line.checked) continue;
        const lineFamily = groceryLineFamily(line, foodsById);
        if (lineFamily === itemFamily) return true;
    }
    return false;
}
function allergenNeedle(
    code: AllergenCode,
    otherLabel: string | null,
): string[] {
    if (code === "other") {
        return otherLabel ? [otherLabel.toLowerCase()] : [];
    }
    return [code.replaceAll("_", " "), ALLERGEN_LABELS[code].toLowerCase()];
}

export type GroceryAllergenMatch =
    { members: GroceryAllergenMember[]; labels: string[] } | "unknown";

/** Pure matcher: hit members in input order, allergen labels in insertion order (Set). */
export function matchGroceryAllergens(
    displayName: string,
    members: GroceryAllergenMember[],
    foodAllergens?: readonly string[] | null,
): GroceryAllergenMatch | null {
    if (foodAllergens != null) {
        const hay = new Set(
            foodAllergens.map((code) => code.trim().toLowerCase()),
        );
        const hitMembers: GroceryAllergenMember[] = [];
        const hitCodes = new Set<string>();
        for (const member of members) {
            const matched = member.allergens.filter((row) => {
                if (row.allergen === "other") {
                    const label = row.otherLabel?.trim().toLowerCase();
                    return (
                        hay.has("other") ||
                        (label
                            ? displayName.toLowerCase().includes(label)
                            : false)
                    );
                }
                return hay.has(row.allergen);
            });
            if (matched.length === 0) continue;
            hitMembers.push(member);
            for (const row of matched) {
                hitCodes.add(
                    row.allergen === "other"
                        ? (row.otherLabel ?? "allergen")
                        : ALLERGEN_LABELS[row.allergen].toLowerCase(),
                );
            }
        }
        if (hitMembers.length === 0) return null;
        return { members: hitMembers, labels: [...hitCodes] };
    }
    const haystack = displayName.toLowerCase();
    const hitMembers: GroceryAllergenMember[] = [];
    const hitCodes = new Set<string>();
    for (const member of members) {
        const matched = member.allergens.some((row) =>
            allergenNeedle(row.allergen, row.otherLabel).some((needle) =>
                needle ? haystack.includes(needle) : false,
            ),
        );
        if (!matched) continue;
        hitMembers.push(member);
        for (const row of member.allergens) {
            for (const needle of allergenNeedle(row.allergen, row.otherLabel)) {
                if (needle && haystack.includes(needle)) hitCodes.add(needle);
            }
        }
    }
    if (hitMembers.length === 0) {
        const anyAllergen = members.some((row) => row.allergens.length > 0);
        if (!anyAllergen) return null;
        return "unknown";
    }
    return { members: hitMembers, labels: [...hitCodes] };
}

function allergenHitNotice(
    subject:
        { kind: "grocery_line"; id: string } | { kind: "recipe"; id: string },
    match: { members: GroceryAllergenMember[]; labels: string[] },
): Notice {
    const code =
        subject.kind === "grocery_line"
            ? "grocery.allergen"
            : "recipe.allergen";
    return {
        code,
        severity: NOTICE_SEVERITY[code],
        subject,
        related: match.members.map((member) => ({
            kind: "member" as const,
            id: member.userId ?? member.displayName,
            name: member.displayName,
        })),
        params: { allergens: match.labels },
    };
}
export function groceryAllergenWarning(
    displayName: string,
    members: GroceryAllergenMember[],
    foodAllergens?: readonly string[] | null,
): GroceryAllergenWarning | null {
    const match = matchGroceryAllergens(displayName, members, foodAllergens);
    if (match == null) return null;
    if (match === "unknown") {
        return { blocking: false, text: UNKNOWN_ALLERGEN_TEXT };
    }
    return {
        blocking: true,
        text: noticeSentence(
            allergenHitNotice({ kind: "grocery_line", id: "" }, match),
        ),
    };
}
