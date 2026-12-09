import type { FridgeItem } from "./fridge.js";
import { type GroceryLine } from "./grocery.js";
import { NOTICE_SEVERITY, type Notice } from "./notices.js";
import { daysUntilExpiry } from "./stock.js";
export function groceryRestockNotices(
    lines: readonly GroceryLine[],
    fridgeItems: readonly FridgeItem[],
    today: string,
): Notice[] {
    const byId = new Map(fridgeItems.map((item) => [item.id, item]));
    const out: Notice[] = [];
    for (const line of lines) {
        if (line.checked || line.source !== "restock") continue;
        const sourceId = line.sourceFridgeItemId;
        const item = sourceId ? byId.get(sourceId) : undefined;
        const params: Record<string, string | number | string[]> = {
            name: line.displayName,
        };
        const related: Notice["related"] = [];
        if (item) {
            params.itemName = item.displayName;
            params.expiresOn = item.expiresOn ?? "";
            if (item.expiresOn) {
                params.daysLeft = daysUntilExpiry(today, item.expiresOn);
            }
            related.push({
                kind: "fridge_item",
                id: item.id,
                name: item.displayName,
            });
        }
        out.push({
            code: "grocery.restocked",
            severity: NOTICE_SEVERITY["grocery.restocked"],
            subject: { kind: "grocery_line", id: line.id },
            related,
            params,
        });
    }
    return out;
}
