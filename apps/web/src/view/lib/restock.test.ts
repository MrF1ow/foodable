import { expect, test } from "bun:test";
import { newFood } from "./foods.js";
import { type GroceryLine } from "./grocery.js";
import { noticeCodeDismissible, noticeSentence } from "../../copy/notices.js";
import { groceryRestockNotices } from "./restock.js";
import type { FridgeItem } from "./fridge.js";

const HH = "hh-restock";
const TODAY = "2026-06-01";

function addDays(iso: string, days: number): string {
    const [y, m, d] = iso.split("-").map(Number);
    return new Date(Date.UTC(y!, m! - 1, d! + days)).toISOString().slice(0, 10);
}

function fridgeFood(
    over: Partial<FridgeItem> & Pick<FridgeItem, "id" | "foodId" | "expiresOn">,
): FridgeItem {
    return {
        householdId: HH,
        kind: "food",
        displayName: "Item",
        quantity: { amount: 1, unit: "each" },
        locationId: "loc",
        openedOn: null,
        purchasedOn: null,
        ...over,
    };
}
test("groceryRestockNotices sentences and filtering", async () => {
    const line: GroceryLine = {
        id: "ln",
        householdId: HH,
        storeId: "s",
        sectionId: "sec",
        kind: "food",
        displayName: "Milk",
        quantity: { amount: 1, unit: "l" },
        foodId: "f",
        checked: false,
        source: "restock",
        sourceFridgeItemId: "fi",
        note: null,
    };
    const item = fridgeFood({
        id: "fi",
        foodId: "f",
        expiresOn: addDays(TODAY, 3),
        displayName: "Whole milk",
    });
    const n = groceryRestockNotices([line], [item], TODAY)[0]!;
    expect(noticeSentence(n)).toContain("Thursday");
    const todayItem = fridgeFood({
        id: "fi-today",
        foodId: "f",
        expiresOn: TODAY,
        displayName: "Whole milk",
    });
    expect(
        noticeSentence(
            groceryRestockNotices(
                [{ ...line, sourceFridgeItemId: todayItem.id }],
                [todayItem],
                TODAY,
            )[0]!,
        ),
    ).toContain("today");
    const tomorrow = addDays(TODAY, 1);
    const tomorrowItem = fridgeFood({
        id: "fi-tom",
        foodId: "f",
        expiresOn: tomorrow,
        displayName: "Whole milk",
    });
    expect(
        noticeSentence(
            groceryRestockNotices(
                [{ ...line, sourceFridgeItemId: tomorrowItem.id }],
                [tomorrowItem],
                TODAY,
            )[0]!,
        ),
    ).toContain("tomorrow");
    const expiredItem = fridgeFood({
        id: "fi-exp",
        foodId: "f",
        expiresOn: addDays(TODAY, -1),
        displayName: "Whole milk",
    });
    expect(
        noticeSentence(
            groceryRestockNotices(
                [{ ...line, sourceFridgeItemId: expiredItem.id }],
                [expiredItem],
                TODAY,
            )[0]!,
        ),
    ).toContain("expired");
    expect(
        noticeSentence(
            groceryRestockNotices(
                [{ ...line, sourceFridgeItemId: null }],
                [],
                TODAY,
            )[0]!,
        ),
    ).toBe("Added by restock");
    const undated = fridgeFood({
        id: "fi-undated",
        foodId: "f",
        expiresOn: null,
        displayName: "Whole milk",
    });
    expect(
        noticeSentence(
            groceryRestockNotices(
                [{ ...line, sourceFridgeItemId: undated.id }],
                [undated],
                TODAY,
            )[0]!,
        ),
    ).toBe("Added by restock");
    expect(noticeCodeDismissible("grocery.restocked")).toBe(true);
    expect(
        groceryRestockNotices([{ ...line, checked: true }], [item], TODAY),
    ).toHaveLength(0);
    expect(
        groceryRestockNotices([{ ...line, source: "manual" }], [item], TODAY),
    ).toHaveLength(0);
});
// 2026-06-01 is a Monday (weekday 1).
const LIST_STORES = [{ id: "store-1", name: "Corner" }];
function lowRice(over: Partial<ReturnType<typeof newFood>> = {}) {
    // No schedule and empty stock: due only because it is low.
    return newFood({
        householdId: HH,
        kind: "food",
        name: "Rice",
        restockWhenLow: true,
        restockLowLevel: 1,
        usualAmount: { amount: 4, unit: "each" },
        ...over,
    });
}
