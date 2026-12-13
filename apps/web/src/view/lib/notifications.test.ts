import { describe, expect, test } from "bun:test";
import {
    NOTIFICATION_KINDS,
    NOTIFICATION_KIND_IDS,
} from "./notification-kinds.js";
import {
    inboxFor,
    isNewNotification,
    kindEnabled,
    type NotificationRow,
} from "./notifications.js";
import {
    dismissalKey,
    dismissalKeyString,
    type NoticeDismissal,
} from "./notice-dismissals.js";
import { type Notice, type NoticeCode } from "./notices.js";

const HOUSEHOLD = "h1";

const ADAM = "00000000-0000-4000-8000-000000000002";
const MIA = "00000000-0000-4000-8000-000000000003";
const NOW = new Date("2026-11-21T12:00:00.000Z");

let nextId = 0;
const newId = () => `n${++nextId}`;

function notice(
    code: NoticeCode,
    subjectId: string,
    subjectKind: Notice["subject"]["kind"] = "fridge_item",
    params: Notice["params"] = {},
): Notice {
    return {
        code,
        severity: "info",
        subject: { kind: subjectKind, id: subjectId } as Notice["subject"],
        related: [],
        params,
    };
}

const expiring = (id: string) => notice("fridge.expiring", id);
const allergen = (id: string) => notice("grocery.allergen", id, "grocery_line");
const weighIn = (userId: string, lastOn = "2026-11-10") =>
    notice("nutrition.weigh_in_due", userId, "member", {
        dismissScope: lastOn,
    });

function openRow(
    over: Partial<NotificationRow> & Pick<NotificationRow, "noticeKey">,
): NotificationRow {
    return {
        id: newId(),
        householdId: HOUSEHOLD,
        recipientUserId: MIA,
        kind: "food_expiring",
        bucket: "household",
        source: "condition",
        subjectKind: null,
        subjectId: null,
        actorUserId: null,
        payload: {},
        createdAt: "2026-11-20T08:00:00.000Z",
        readAt: null,
        snoozedUntil: null,
        snoozedBy: null,
        dismissedAt: null,
        dismissedBy: null,
        resolvedAt: null,
        ...over,
    };
}

describe("kinds registry", () => {
    test("every kind has a spec, Allergens cannot be turned off, and only it", () => {
        // The retired week_plan_changes kind still reads in the inbox but has no Settings row.
        expect(NOTIFICATION_KIND_IDS).toHaveLength(6);
        expect(NOTIFICATION_KIND_IDS).not.toContain("week_plan_changes");
        expect(NOTIFICATION_KINDS.week_plan_changes.id).toBe(
            "week_plan_changes",
        );
        for (const id of NOTIFICATION_KIND_IDS) {
            expect(NOTIFICATION_KINDS[id].id).toBe(id);
        }
        const locked = NOTIFICATION_KIND_IDS.filter(
            (id) => !NOTIFICATION_KINDS[id].canDisable,
        );
        expect(locked).toEqual(["allergens"]);
        expect(NOTIFICATION_KINDS.allergens.defaultOn).toBe(true);
    });

    test("buckets, sources and defaults follow the approved table", () => {
        const table = NOTIFICATION_KIND_IDS.map((id) => {
            const k = NOTIFICATION_KINDS[id];
            return [id, k.source, k.bucket, k.defaultOn];
        });
        expect(table).toEqual([
            ["allergens", "condition", "household", true],
            ["food_expiring", "condition", "household", true],
            ["running_low", "condition", "household", true],
            ["weigh_in_due", "condition", "personal", true],
            ["recipe_changes", "event", "household", false],
            ["new_usuals", "event", "household", false],
        ]);
    });
});

describe("kindEnabled and setPref", () => {
    const pref = (
        kind: "food_expiring" | "recipe_changes",
        enabled: boolean,
    ) => ({
        householdId: HOUSEHOLD,
        userId: MIA,
        kind,
        enabled,
        updatedAt: NOW.toISOString(),
    });

    test("kindEnabled is the registry default unless the person has a row", () => {
        expect(kindEnabled([], "food_expiring")).toBe(true);
        expect(kindEnabled([], "recipe_changes")).toBe(false);
        expect(
            kindEnabled([pref("food_expiring", false)], "food_expiring"),
        ).toBe(false);
        expect(
            kindEnabled([pref("recipe_changes", true)], "recipe_changes"),
        ).toBe(true);
    });

    test("Allergens is always on, whatever a stored row says", () => {
        expect(
            kindEnabled(
                [{ ...pref("food_expiring", false), kind: "allergens" }],
                "allergens",
            ),
        ).toBe(true);
    });
});

describe("inboxFor", () => {
    const TZ = "UTC";
    const mine = (over: Partial<NotificationRow> & { noticeKey: string }) =>
        openRow({ recipientUserId: MIA, ...over });
    const view = (
        rows: NotificationRow[],
        extra: Partial<Parameters<typeof inboxFor>[0]> = {},
    ) =>
        inboxFor({
            rows,
            prefs: [],
            now: NOW,
            timezone: TZ,
            householdDismissals: [],
            ...extra,
        });

    test("splits today from earlier, newest first, and counts unread", () => {
        const a = mine({
            noticeKey: "a",
            createdAt: "2026-11-21T09:00:00.000Z",
        });
        const b = mine({
            noticeKey: "b",
            createdAt: "2026-11-21T10:00:00.000Z",
        });
        const c = mine({
            noticeKey: "c",
            createdAt: "2026-11-20T10:00:00.000Z",
            readAt: "2026-11-20T11:00:00.000Z",
        });
        const out = view([a, c, b]);
        expect(out.today.map((r) => r.noticeKey)).toEqual(["b", "a"]);
        expect(out.earlier.map((r) => r.noticeKey)).toEqual(["c"]);
        expect(out.snoozed).toEqual([]);
        expect(out.unread).toBe(2);
    });

    test("today is the local day in the given timezone", () => {
        const row = mine({
            noticeKey: "a",
            createdAt: "2026-11-21T03:00:00.000Z",
        });
        expect(view([row], { timezone: "UTC" }).today).toHaveLength(1);
        // 03:00Z is still the 20th in Los Angeles; now (12:00Z) is the 21st.
        const la = view([row], { timezone: "America/Los_Angeles" });
        expect(la.today).toEqual([]);
        expect(la.earlier).toHaveLength(1);
    });

    test("a snoozed row waits in snoozed and is not unread; once its time passes it is back", () => {
        const row = mine({
            noticeKey: "a",
            snoozedUntil: "2026-11-21T18:00:00.000Z",
        });
        const during = view([row]);
        expect(during.snoozed.map((r) => r.id)).toEqual([row.id]);
        expect(during.today).toEqual([]);
        expect(during.earlier).toEqual([]);
        expect(during.unread).toBe(0);

        const after = view([row], {
            now: new Date("2026-11-21T18:00:00.000Z"),
        });
        expect(after.snoozed).toEqual([]);
        expect(after.earlier).toHaveLength(1);
        expect(after.unread).toBe(1);
    });

    test("dismissed, resolved and kind-off rows are not shown", () => {
        const rows = [
            mine({ noticeKey: "dismissed", dismissedAt: NOW.toISOString() }),
            mine({ noticeKey: "resolved", resolvedAt: NOW.toISOString() }),
            mine({ noticeKey: "off", kind: "running_low" }),
            mine({ noticeKey: "shown" }),
        ];
        const out = view(rows, {
            prefs: [
                {
                    householdId: HOUSEHOLD,
                    userId: MIA,
                    kind: "running_low",
                    enabled: false,
                    updatedAt: NOW.toISOString(),
                },
            ],
        });
        expect([...out.today, ...out.earlier].map((r) => r.noticeKey)).toEqual([
            "shown",
        ]);
        expect(out.unread).toBe(1);
    });

    test("an Allergens row is shown even if a preference row says off", () => {
        const row = mine({ noticeKey: "a", kind: "allergens" });
        const out = view([row], {
            prefs: [
                {
                    householdId: HOUSEHOLD,
                    userId: MIA,
                    kind: "allergens",
                    enabled: false,
                    updatedAt: NOW.toISOString(),
                },
            ],
        });
        expect(out.earlier).toHaveLength(1);
    });

    test("bucket filters personal from household", () => {
        const rows = [
            mine({ noticeKey: "h" }),
            mine({ noticeKey: "p", kind: "weigh_in_due", bucket: "personal" }),
        ];
        expect(
            view(rows, { bucket: "personal" }).earlier.map((r) => r.noticeKey),
        ).toEqual(["p"]);
        expect(
            view(rows, { bucket: "household" }).earlier.map((r) => r.noticeKey),
        ).toEqual(["h"]);
        expect(view(rows, { bucket: "all" }).earlier).toHaveLength(2);
        expect(view(rows).earlier).toHaveLength(2);
    });

    test("a condition dismissed household-wide is hidden even before its row says so", () => {
        const n = expiring("f1");
        const k = dismissalKey(n);
        const row = mine({ noticeKey: dismissalKeyString(k) });
        const other = mine({
            noticeKey: dismissalKeyString(dismissalKey(expiring("f2"))),
        });
        const out = view([row, other], {
            householdDismissals: [
                {
                    id: "d1",
                    householdId: HOUSEHOLD,
                    code: k.code,
                    subjectKind: k.subjectKind,
                    subjectId: k.subjectId,
                    relatedKey: k.relatedKey,
                    dismissedBy: ADAM,
                    createdAt: NOW.toISOString(),
                },
            ],
        });
        expect(out.earlier.map((r) => r.id)).toEqual([other.id]);
    });

    test("a personal row honours a household dismissal only when its own person made it", () => {
        const n = weighIn(MIA);
        const k = dismissalKey(n);
        const row = mine({
            noticeKey: dismissalKeyString(k),
            kind: "weigh_in_due",
            bucket: "personal",
        });
        const dismissal = (by: string): NoticeDismissal => ({
            id: "d1",
            householdId: HOUSEHOLD,
            ...k,
            dismissedBy: by,
            createdAt: NOW.toISOString(),
        });
        expect(
            view([row], { householdDismissals: [dismissal(ADAM)] }).earlier,
        ).toHaveLength(1);
        expect(
            view([row], { householdDismissals: [dismissal(MIA)] }).earlier,
        ).toHaveLength(0);
    });

    test("an Allergens row ignores a household dismissal", () => {
        const n = allergen("g1");
        const k = dismissalKey(n);
        const row = mine({
            noticeKey: dismissalKeyString(k),
            kind: "allergens",
        });
        const out = view([row], {
            householdDismissals: [
                {
                    id: "d1",
                    householdId: HOUSEHOLD,
                    code: k.code,
                    subjectKind: k.subjectKind,
                    subjectId: k.subjectId,
                    relatedKey: k.relatedKey,
                    dismissedBy: ADAM,
                    createdAt: NOW.toISOString(),
                },
            ],
        });
        expect(out.earlier).toHaveLength(1);
    });
});

describe("a row back from its snooze", () => {
    const readAt = "2026-11-20T09:00:00.000Z";
    const snoozedUntil = "2026-11-21T09:00:00.000Z";

    test("is new: the inbox counts it unread and isNewNotification agrees", () => {
        const back = openRow({
            noticeKey: "event:back",
            readAt,
            snoozedUntil,
        });
        const plainRead = openRow({ noticeKey: "event:read", readAt });
        expect(isNewNotification(back, NOW)).toBe(true);
        expect(isNewNotification(plainRead, NOW)).toBe(false);
        // Still waiting: not back yet, so not new.
        expect(
            isNewNotification(back, new Date("2026-11-21T08:00:00.000Z")),
        ).toBe(false);
        const inbox = inboxFor({
            rows: [back, plainRead],
            prefs: [],
            now: NOW,
            householdDismissals: [],
            timezone: "UTC",
        });
        expect(inbox.unread).toBe(1);
    });
});
