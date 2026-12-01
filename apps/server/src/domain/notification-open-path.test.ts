import { describe, expect, test } from "bun:test";
import { APP_PATHS } from "../web/route-map.js";
import {
    NOTIFICATION_OPEN_PATHS,
    notificationOpenPath,
    type NotificationRow,
} from "./notifications.js";

function row(over: Partial<NotificationRow>): NotificationRow {
    return {
        id: "n1",
        householdId: "h1",
        recipientUserId: "u1",
        kind: "food_expiring",
        bucket: "household",
        source: "condition",
        noticeKey: "k",
        subjectKind: null,
        subjectId: null,
        actorUserId: null,
        payload: {},
        createdAt: "2026-11-30T09:00:00.000Z",
        readAt: null,
        snoozedUntil: null,
        snoozedBy: null,
        dismissedAt: null,
        dismissedBy: null,
        resolvedAt: null,
        ...over,
    };
}

describe("the notification open paths", () => {
    test("each one is the household app's own path (the web route map owns the paths, the tools carry them)", () => {
        for (const [name, path] of Object.entries(NOTIFICATION_OPEN_PATHS)) {
            const appPath: string = APP_PATHS[name as keyof typeof APP_PATHS];
            expect(path as string).toBe(appPath);
        }
    });

    test.each([
        [{ kind: "food_expiring" }, "/kitchen/fridge"],
        [{ kind: "running_low" }, "/kitchen/groceries"],
        [{ kind: "weigh_in_due" }, "/"],
        [{ kind: "recipe_changes" }, "/recipes"],
        [{ kind: "week_plan_changes" }, "/recipes"],
        [{ kind: "new_usuals" }, "/kitchen/usuals"],
        [
            { kind: "allergens", subjectKind: "recipe", subjectId: "r1" },
            "/recipes/r1",
        ],
        [{ kind: "allergens", subjectKind: "recipe" }, "/recipes"],
        [{ kind: "allergens", subjectKind: "fridge_item" }, "/kitchen/fridge"],
        [
            { kind: "allergens", subjectKind: "food", subjectId: "f1" },
            "/foods/f1",
        ],
        [{ kind: "allergens", subjectKind: "food" }, "/kitchen/groceries"],
        [
            { kind: "allergens", subjectKind: "grocery_line" },
            "/kitchen/groceries",
        ],
    ] as const)("%p opens %s", (over, expected) => {
        expect(
            notificationOpenPath(row(over as Partial<NotificationRow>)),
        ).toBe(expected);
    });
});
