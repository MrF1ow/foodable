import { describe, expect, test } from "bun:test";
import { NOTIFICATION_KIND_IDS } from "../view/lib/notification-kinds.js";

import { NOTIFICATION_KIND_LABELS } from "./notifications.js";

describe("NOTIFICATION_KIND_LABELS", () => {
    test("every kind has a label, and Allergens reads as it does in Settings", () => {
        for (const kind of NOTIFICATION_KIND_IDS) {
            expect(NOTIFICATION_KIND_LABELS[kind].length).toBeGreaterThan(0);
        }
        expect(NOTIFICATION_KIND_LABELS.food_expiring).toBe("Food expiring");
        expect(NOTIFICATION_KIND_LABELS.recipe_changes).toBe(
            "Recipe changes by others",
        );
        expect(NOTIFICATION_KIND_LABELS.allergens).toBe("Allergens");
    });
});
