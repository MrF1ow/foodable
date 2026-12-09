export const NAMED_ALLERGENS = [
    "peanut",
    "tree_nut",
    "milk",
    "egg",
    "wheat",
    "soy",
    "fish",
    "shellfish",
    "sesame",
] as const;

export const ALLERGEN_OTHER = "other" as const;

export type NamedAllergen = (typeof NAMED_ALLERGENS)[number];
export type AllergenCode = NamedAllergen | typeof ALLERGEN_OTHER;

export const ALLERGEN_LABELS: Record<AllergenCode, string> = {
    peanut: "Peanut",
    tree_nut: "Tree nut",
    milk: "Milk",
    egg: "Egg",
    wheat: "Wheat",
    soy: "Soy",
    fish: "Fish",
    shellfish: "Shellfish",
    sesame: "Sesame",
    other: "Other",
};

export type StoreRule = {
    id: string;
    householdId: string;
    storeId: string;
    body: string;
    sortOrder: number;
};
export type MemberAllergen = {
    id: string;
    householdId: string;
    userId: string;
    allergen: AllergenCode;
    otherLabel: string | null;
};
export function isNamedAllergen(value: string): value is NamedAllergen {
    return (NAMED_ALLERGENS as readonly string[]).includes(value);
}

export function isAllergenCode(value: string): value is AllergenCode {
    return isNamedAllergen(value) || value === ALLERGEN_OTHER;
}
