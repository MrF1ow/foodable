import {
    dismissalKeyString,
    type NoticeDismissal,
} from "./notice-dismissals.js";
import {
    NOTIFICATION_KINDS,
    type NotificationBucket,
    type NotificationKind,
    type NotificationSource,
} from "./notification-kinds.js";
import { dateInTz } from "./tz.js";

/** One stored notification: one row per person. Timestamps are ISO strings. */
export type NotificationRow = {
    id: string;
    householdId: string;
    recipientUserId: string;
    kind: NotificationKind;
    bucket: NotificationBucket;
    source: NotificationSource;
    /** A condition's `dismissalKeyString`, or `event:<uuid>`. */
    noticeKey: string;
    subjectKind: string | null;
    subjectId: string | null;
    actorUserId: string | null;
    /** Sentence parameters; an event freezes its names here at write time. */
    payload: Record<string, unknown>;
    createdAt: string;
    readAt: string | null;
    snoozedUntil: string | null;
    snoozedBy: string | null;
    dismissedAt: string | null;
    dismissedBy: string | null;
    resolvedAt: string | null;
};
/** A person's choice for one kind. A row exists only when it differs from the
 * kind's default. */
export type NotificationPref = {
    householdId: string;
    userId: string;
    kind: NotificationKind;
    enabled: boolean;
    updatedAt: string;
};
/** Why a notification action was refused. `forbidden` carries the reason
 * `can()` gave; `not_found` is a row that does not exist (or is not open);
 * `locked` is a kind that is always on and never dismissed (Allergens);
 * `invalid` is input that makes no sense (a snooze in the past). */
export class NotificationActionError extends Error {
    readonly reason: string;

    constructor(
        readonly code: "forbidden" | "not_found" | "locked" | "invalid",
        reason: string,
    ) {
        super(reason);
        this.name = "NotificationActionError";
        this.reason = reason;
    }
}

/** Whether the person gets this kind: the registry default unless they have a
 * row. `prefs` are one person's rows. Allergens is on whatever a row says. */
export function kindEnabled(
    prefs: readonly Pick<NotificationPref, "kind" | "enabled">[],
    kind: NotificationKind,
): boolean {
    const spec = NOTIFICATION_KINDS[kind];
    if (!spec.canDisable) return true;
    const row = prefs.find((p) => p.kind === kind);
    return row ? row.enabled : spec.defaultOn;
}
/** Whether a row counts as new to its person: never opened, or back from a
 * snooze that ended after they last opened it. The one rule for "unread": the
 * bell's dot, the inbox, `list_notices` and `markRead` all ask it, so marking
 * read clears whatever made a row new. */
export function isNewNotification(
    row: Pick<NotificationRow, "readAt" | "snoozedUntil">,
    now: Date,
): boolean {
    if (row.readAt === null) return true;
    return (
        row.snoozedUntil !== null &&
        row.snoozedUntil <= now.toISOString() &&
        row.readAt < row.snoozedUntil
    );
}

export type Inbox = {
    /** Visible rows that are new (`isNewNotification`), snoozed ones not
     * counted. */
    unread: number;
    today: NotificationRow[];
    earlier: NotificationRow[];
    snoozed: NotificationRow[];
};

/** One person's inbox. Pass that person's rows and preference rows. A row is
 * hidden when it is dismissed, resolved, or its kind is off; a condition also
 * hides under a household dismissal (the one store a dismiss for everyone
 * writes); a personal row honours only the dismissal its own person made.
 * A snooze whose time has passed is back in the list. */
export function inboxFor(input: {
    rows: readonly NotificationRow[];
    prefs: readonly NotificationPref[];
    now: Date;
    bucket?: NotificationBucket | "all";
    /** Household-wide dismissals, to hide a condition they cover. */
    householdDismissals: readonly NoticeDismissal[];
    /** IANA zone that decides which rows are "today". */
    timezone: string;
}): Inbox {
    const tz = input.timezone;
    const nowIso = input.now.toISOString();
    const today = dateInTz(input.now, tz);
    // Key -> who dismissed it (null when unknown).
    const dismissedBy = new Map<string, Set<string | null>>();
    for (const d of input.householdDismissals) {
        const key = dismissalKeyString({
            code: d.code,
            subjectKind: d.subjectKind,
            subjectId: d.subjectId,
            relatedKey: d.relatedKey,
        });
        const who = dismissedBy.get(key) ?? new Set<string | null>();
        who.add(d.dismissedBy);
        dismissedBy.set(key, who);
    }
    const hiddenByHousehold = (row: NotificationRow): boolean => {
        const who = dismissedBy.get(row.noticeKey);
        if (!who) return false;
        // Only its person dismisses a personal notification.
        return row.bucket === "personal" ? who.has(row.recipientUserId) : true;
    };
    const bucket = input.bucket ?? "all";
    const visible = input.rows.filter((row) => {
        if (row.resolvedAt !== null || row.dismissedAt !== null) return false;
        if (bucket !== "all" && row.bucket !== bucket) return false;
        if (!kindEnabled(input.prefs, row.kind)) return false;
        const locked = !NOTIFICATION_KINDS[row.kind].canDisable;
        if (!locked && row.source === "condition" && hiddenByHousehold(row)) {
            return false;
        }
        return true;
    });
    const newestFirst = (a: NotificationRow, b: NotificationRow) =>
        b.createdAt.localeCompare(a.createdAt);
    const waiting = (row: NotificationRow) =>
        row.snoozedUntil !== null && row.snoozedUntil > nowIso;
    const shown = visible.filter((r) => !waiting(r)).sort(newestFirst);
    return {
        unread: shown.filter((r) => isNewNotification(r, input.now)).length,
        today: shown.filter((r) => dateInTz(r.createdAt, tz) === today),
        earlier: shown.filter((r) => dateInTz(r.createdAt, tz) !== today),
        snoozed: visible
            .filter(waiting)
            .sort((a, b) => a.snoozedUntil!.localeCompare(b.snoozedUntil!)),
    };
}
