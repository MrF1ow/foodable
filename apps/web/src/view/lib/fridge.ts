import { isCalendarDate } from "./insights.js";

export type FridgeKind = "food" | "supply";

export type FridgeQuantity = { amount: number; unit: string };

export type FridgeLocation = {
    id: string;
    householdId: string;
    name: string;
    sortOrder: number;
};

export type FridgeItem = {
    id: string;
    householdId: string;
    locationId: string;
    kind: FridgeKind;
    displayName: string;
    quantity: FridgeQuantity;
    foodId: string | null;
    purchasedOn?: string | null;
    openedOn?: string | null;
    expiresOn?: string | null;
};

export type FridgeSnapshot = {
    locations: FridgeLocation[];
    items: FridgeItem[];
};

/** The fridge reads the pure functions here make: the web answers them from the api's rows (`view/recipes.ts`), never from a database. */
export type FridgeReads = {
    listLocations(householdId: string): Promise<FridgeLocation[]>;
    listItems(householdId: string): Promise<FridgeItem[]>;
};

export class FridgeInputError extends Error {
    readonly code = "fridge_input" as const;

    constructor(message: string) {
        super(message);
        this.name = "FridgeInputError";
    }
}
export async function listFridge(
    store: FridgeReads,
    householdId: string,
): Promise<FridgeSnapshot> {
    const [locations, items] = await Promise.all([
        store.listLocations(householdId),
        store.listItems(householdId),
    ]);
    return { locations, items };
}
/** Default freeze expiry: household today plus three months, day clamped to month end. */
export function defaultFreezeExpiry(todayIso: string): string {
    if (!isCalendarDate(todayIso)) {
        throw new FridgeInputError("Invalid date.");
    }
    const y = Number(todayIso.slice(0, 4));
    const m0 = Number(todayIso.slice(5, 7)) - 1;
    const d = Number(todayIso.slice(8, 10));
    let targetYear = y;
    let targetMonth = m0 + 3;
    while (targetMonth > 11) {
        targetMonth -= 12;
        targetYear += 1;
    }
    while (targetMonth < 0) {
        targetMonth += 12;
        targetYear -= 1;
    }
    const lastDay = new Date(
        Date.UTC(targetYear, targetMonth + 1, 0),
    ).getUTCDate();
    const day = Math.min(d, lastDay);
    const mm = String(targetMonth + 1).padStart(2, "0");
    const dd = String(day).padStart(2, "0");
    return `${targetYear}-${mm}-${dd}`;
}
export function fridgeItemFromRow(row: {
    id: unknown;
    household_id: unknown;
    location_id: unknown;
    kind: unknown;
    display_name: unknown;
    amount: unknown;
    unit: unknown;
    food_id?: unknown;
    purchased_on?: unknown;
    opened_on?: unknown;
    expires_on?: unknown;
}): FridgeItem {
    const kind = row.kind === "supply" ? "supply" : "food";
    const dateOrNull = (value: unknown): string | null =>
        value == null || value === "" ? null : String(value).slice(0, 10);
    return {
        id: String(row.id),
        householdId: String(row.household_id),
        locationId: String(row.location_id),
        kind,
        displayName: String(row.display_name),
        quantity: {
            amount: Number(row.amount),
            unit: String(row.unit),
        },
        foodId:
            row.food_id == null || row.food_id === ""
                ? null
                : String(row.food_id),
        purchasedOn: dateOrNull(row.purchased_on),
        openedOn: dateOrNull(row.opened_on),
        expiresOn: dateOrNull(row.expires_on),
    };
}
