import type { GroceryLine } from "./grocery.js";
import { type GroceryStore } from "./settings.js";
export type GroceryLineCounts = {
    byStore: Map<string, number>;
    bySection: Map<string, number>;
};

/** How many lines are on the list per store and per section ("5 on the list"). */
export function groceryLineCounts(
    lines: readonly Pick<GroceryLine, "storeId" | "sectionId">[],
): GroceryLineCounts {
    const byStore = new Map<string, number>();
    const bySection = new Map<string, number>();
    for (const line of lines) {
        byStore.set(line.storeId, (byStore.get(line.storeId) ?? 0) + 1);
        bySection.set(line.sectionId, (bySection.get(line.sectionId) ?? 0) + 1);
    }
    return { byStore, bySection };
}
/**
 * Where "Move N lines to …" sends a deleted store's lines: the default store
 * when it is another store, else the first other store. Null when the store
 * is the only one, so the only choice left is deleting its lines.
 */
export function deleteMoveTarget(
    stores: readonly GroceryStore[],
    storeId: string,
    defaultStoreId: string | null,
): GroceryStore | null {
    const others = stores.filter((row) => row.id !== storeId);
    return others.find((row) => row.id === defaultStoreId) ?? others[0] ?? null;
}
