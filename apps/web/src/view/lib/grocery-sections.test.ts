import { expect, test } from "bun:test";
import { type GroceryLine } from "./grocery.js";
import { deleteMoveTarget, groceryLineCounts } from "./grocery-sections.js";

const HH = "hh-1";
test("groceryLineCounts counts lines per store and per section", () => {
    const line = (id: string, storeId: string, sectionId: string) =>
        ({ id, storeId, sectionId }) as GroceryLine;
    const counts = groceryLineCounts([
        line("1", "a", "a-produce"),
        line("2", "a", "a-produce"),
        line("3", "a", "a-dairy"),
        line("4", "b", "b-other"),
    ]);
    expect(counts.byStore.get("a")).toBe(3);
    expect(counts.byStore.get("b")).toBe(1);
    expect(counts.byStore.get("c")).toBeUndefined();
    expect(counts.bySection.get("a-produce")).toBe(2);
    expect(counts.bySection.get("b-other")).toBe(1);
});
test("deleteMoveTarget prefers the default store, else the first other store", () => {
    const stores = ["a", "b", "c"].map((id, sortOrder) => ({
        id,
        householdId: HH,
        name: id.toUpperCase(),
        sortOrder,
    }));
    expect(deleteMoveTarget(stores, "a", "c")?.id).toBe("c");
    expect(deleteMoveTarget(stores, "a", null)?.id).toBe("b");
    // The default store itself is being deleted: fall back to the first other.
    expect(deleteMoveTarget(stores, "c", "c")?.id).toBe("a");
    expect(deleteMoveTarget(stores, "a", "gone")?.id).toBe("b");
    expect(deleteMoveTarget(stores.slice(0, 1), "a", "a")).toBeNull();
});
function lineIn(id: string, storeId: string, sectionId: string): GroceryLine {
    return {
        id,
        householdId: HH,
        storeId,
        sectionId,
        kind: "food",
        displayName: id,
        quantity: { amount: 1, unit: "each" },
        foodId: null,
        checked: false,
        source: "manual",
        sourceFridgeItemId: null,
        note: null,
    };
}
const SPLIT = /two calls/;
