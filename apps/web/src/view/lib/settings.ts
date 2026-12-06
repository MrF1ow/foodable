export type GroceryStore = {
    id: string;
    householdId: string;
    name: string;
    sortOrder: number;
};

export type GrocerySection = {
    id: string;
    householdId: string;
    storeId: string;
    name: string;
    sortOrder: number;
    hidden: boolean;
    isOther: boolean;
};
/**
 * How a grocery line with no store of its own picks one. `defaultStoreId` is
 * the household's preferred store: it replaces the first-store fallback, and
 * with `useUsualStore` on it also comes before the list history. Unset (the
 * default), placement is exactly what it was before these preferences existed.
 */
export type GroceryPreferences = {
    defaultStoreId: string | null;
    useUsualStore: boolean;
};
