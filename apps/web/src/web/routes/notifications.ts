import { now as clockNow } from "../../view/lib/clock.js";
import { Hono, type Context, type MiddlewareHandler } from "hono";
import type { ApiSchemas } from "@foodable/contract";
import { ApiCallError, unwrap, webApi } from "../api.js";
import {
    NOTIFICATION_KINDS,
    isNotificationKind,
    type NotificationKind,
} from "../../view/lib/notification-kinds.js";
import {
    NotificationActionError,
    inboxFor,
    isNewNotification,
    type Inbox,
    type NotificationPref,
    type NotificationRow,
} from "../../view/lib/notifications.js";
import type { NoticeDismissal } from "../../view/lib/notice-dismissals.js";
import { can } from "../../view/lib/permissions.js";
import type { HouseholdMember } from "../../view/lib/household.js";
import { knownShell, viewerChromeWithAttention } from "../attention.js";
import { formText } from "../form.js";
import { rowId } from "../kitchen-api.js";
import { requireMember, siteMember } from "../middleware.js";
import {
    inboxHref,
    parseInboxBucket,
    renderNotificationsPage,
    type InboxBucket,
} from "../pages/v2/notifications.js";
import {
    NOTIFICATIONS_SETTINGS_PATH,
    renderSettingsNotificationsV2Page,
} from "../pages/v2/settings-notifications.js";
import { apiProfile } from "../settings-api.js";
import { apiView, NOTIFICATIONS_VIEW, viewFirst } from "../views-api.js";

type InboxRows = ApiSchemas["NotificationsPage"];

/** The inbox's view: its rows and the shell, read first (its sync). */
const INBOX_QUERY = { shell: "true" };

/** A stored row as the inbox reads it. */
export function notificationRowOf(
    row: InboxRows["rows"][number],
): NotificationRow {
    return {
        id: row.id,
        householdId: row.household_id,
        recipientUserId: row.recipient_user_id,
        kind: row.kind as NotificationRow["kind"],
        bucket: row.bucket as NotificationRow["bucket"],
        source: row.source as NotificationRow["source"],
        noticeKey: row.notice_key,
        subjectKind: row.subject_kind,
        subjectId: row.subject_id,
        actorUserId: row.actor_user_id,
        payload: row.payload,
        createdAt: row.created_at,
        readAt: row.read_at,
        snoozedUntil: row.snoozed_until,
        snoozedBy: row.snoozed_by,
        dismissedAt: row.dismissed_at,
        dismissedBy: row.dismissed_by,
        resolvedAt: row.resolved_at,
    };
}

/** The viewer's inbox from the api's rows: `bucket` in `timezone`. */
export function inboxOf(
    rows: InboxRows,
    opts: { now: Date; timezone: string; bucket?: InboxBucket | "all" },
): Inbox {
    return inboxFor({
        rows: rows.rows.map(notificationRowOf),
        prefs: rows.prefs.map((p): NotificationPref => ({
            householdId: "",
            userId: p.user_id,
            kind: p.kind as NotificationKind,
            enabled: p.enabled,
            updatedAt: "",
        })),
        now: opts.now,
        bucket: opts.bucket,
        householdDismissals: rows.dismissals.map((d): NoticeDismissal => ({
            id: d.id,
            householdId: d.household_id,
            code: d.code as NoticeDismissal["code"],
            subjectKind: d.subject_kind as NoticeDismissal["subjectKind"],
            subjectId: d.subject_id,
            relatedKey: d.related_key,
            dismissedBy: d.dismissed_by,
            createdAt: d.created_at,
        })),
        timezone: opts.timezone,
    });
}

/** The shown rows of an inbox that are new to its person. */
export function newInboxRows(inbox: Inbox, now: Date): NotificationRow[] {
    return [...inbox.today, ...inbox.earlier].filter((row) =>
        isNewNotification(row, now),
    );
}

export type NotificationsRouteDeps = {
    /** Who may use the routes: a household member by default. */
    auth: MiddlewareHandler;
    now: () => Date;
};

/** Settings › Notifications through the api: the session's own choices. */
export const apiNotificationPrefs = {
    async list(
        c: Context,
    ): Promise<{ kind: NotificationKind; enabled: boolean }[]> {
        const found = await unwrap(
            webApi(c).GET("/api/v1/settings/notification-settings"),
        );
        return found.settings.map((s) => ({
            kind: s.kind as NotificationKind,
            enabled: s.enabled,
        }));
    },
    async set(
        c: Context,
        kind: NotificationKind,
        enabled: boolean,
    ): Promise<void> {
        await unwrap(
            webApi(c).PUT("/api/v1/settings/notification-settings/{kind}", {
                params: { path: { kind: kind as never } },
                body: { enabled },
            }),
        );
    },
};

function liveDeps(): NotificationsRouteDeps {
    return { auth: requireMember, now: () => clockNow() };
}

type RefusalStatus = 400 | 403 | 404 | 422;

function statusOf(err: NotificationActionError): RefusalStatus {
    switch (err.code) {
        case "forbidden":
            return 403;
        case "not_found":
            return 404;
        case "locked":
            return 422;
        case "invalid":
            return 400;
    }
}

/** The api's refusal of an action as the inbox shows it; anything else is rethrown. */
function refusalOf(err: unknown): { error: string; status: RefusalStatus } {
    if (
        err instanceof ApiCallError &&
        (err.status === 400 ||
            err.status === 403 ||
            err.status === 404 ||
            err.status === 422) &&
        err.detail
    ) {
        return { error: err.detail, status: err.status };
    }
    throw err;
}

function actorOf(viewer: HouseholdMember) {
    return { userId: viewer.userId, role: viewer.role };
}

/** A load nobody looked at: a HEAD (Hono answers it with the GET handler), or
 * a speculative fetch, which the browser or a proxy says with Sec-Purpose (the
 * standard header), X-Sec-Purpose (older Chromium) or the legacy Purpose. */
function isUnseenLoad(c: Context): boolean {
    if (c.req.method === "HEAD") return true;
    return ["purpose", "sec-purpose", "x-sec-purpose"].some((name) =>
        (c.req.header(name) ?? "").toLowerCase().includes("prefetch"),
    );
}

/** A load the person opened themselves: from a page of this app, or typed,
 * bookmarked or reloaded, as the browser's Sec-Fetch-Site says. Another site
 * can send a signed-in browser here (the session cookie is SameSite=Lax), so
 * a cross-site, same-site or unlabelled load must not clear the dot. */
function isOwnNavigation(c: Context): boolean {
    const site = (c.req.header("sec-fetch-site") ?? "").toLowerCase();
    return site === "same-origin" || site === "none";
}

export function createNotificationsRoutes(
    overrides: Partial<NotificationsRouteDeps> = {},
): Hono {
    const deps: NotificationsRouteDeps = { ...liveDeps(), ...overrides };
    const router = new Hono();

    /** The inbox page. Opening it marks what it shows as read, so the dot in
     * the shell is already off on this response. */
    async function renderInbox(
        c: Context,
        viewer: HouseholdMember,
        bucket: InboxBucket,
        outcome: {
            error?: string;
            status?: RefusalStatus;
            unseen?: boolean;
        } = {},
    ) {
        const now = deps.now();
        // The inbox's one call: the shell first, whose read brings the stored
        // notifications up to date, then the rows as that left them. The
        // chrome uses the shell it answered.
        const view = await apiView(
            c,
            NOTIFICATIONS_VIEW,
            undefined,
            INBOX_QUERY,
        );
        const rows = view.page;
        if (!rows) throw new Error("The inbox needs a household.");
        knownShell(c, { viewer: view.viewer, page: rows.shell ?? null });
        const inbox = inboxOf(rows, {
            now,
            timezone: rows.timezone,
            bucket,
        });
        let marked = new Set<string>();
        // A HEAD, a speculative fetch or a load another site started has not
        // been opened by its person, so it must not clear the dot.
        if (outcome.error === undefined && !outcome.unseen) {
            // Marking read stamps every new row, one back from its snooze too,
            // so the dot clears until the next snooze ends.
            const fresh = newInboxRows(inbox, now).map((row) => row.id);
            // Marking read is a courtesy to the dot: a row gone since the
            // list, or a failed call, must not take the inbox down.
            try {
                if (fresh.length > 0) {
                    await unwrap(
                        webApi(c).POST("/api/v1/notices/notifications/read", {
                            body: { notification_ids: fresh },
                        }),
                    );
                    marked = new Set(fresh);
                }
            } catch (err) {
                const message =
                    err instanceof Error ? err.message : String(err);
                console.error(
                    `[notifications] household=${viewer.householdId.slice(0, 8)} mark read failed: ${message}`,
                );
            }
        }
        const shown = [...inbox.today, ...inbox.earlier, ...inbox.snoozed];
        const memberNames: ReadonlyMap<string, string> | undefined = shown.some(
            (row) => row.source === "event",
        )
            ? new Map(Object.entries(rows.member_names))
            : undefined;
        const chrome = await viewerChromeWithAttention(c, rows.profile, viewer);
        // The bell's dot after the marks above: anything new in the whole
        // inbox (read in UTC, as the bell reads it) that was not just marked.
        const unread = newInboxRows(
            inboxOf(rows, { now, timezone: "UTC" }),
            now,
        ).some((row) => !marked.has(row.id));
        return c.html(
            renderNotificationsPage({
                chrome: { ...chrome, notificationsUnread: unread },
                inbox,
                bucket,
                canDismissEveryone: can(
                    actorOf(viewer),
                    "notification.dismiss_everyone",
                ).ok,
                timezone: rows.timezone,
                now,
                memberNames,
                error: outcome.error,
            }),
            outcome.status ?? 200,
        );
    }

    /** Settings › Notifications: the viewer's own choice for each kind. */
    async function renderSettings(
        c: Context,
        viewer: HouseholdMember,
        outcome: { error?: string; status?: RefusalStatus } = {},
    ) {
        const [prefs, profile] = await Promise.all([
            apiNotificationPrefs.list(c),
            apiProfile(c),
        ]);
        const chrome = await viewerChromeWithAttention(c, profile, viewer);
        return c.html(
            renderSettingsNotificationsV2Page({
                chrome,
                prefs,
                error: outcome.error,
            }),
            outcome.status ?? 200,
        );
    }

    /** Runs one action: 303 back to where it came from (the inbox, or
     * Settings › Notifications when `to` says so), or that page in place with
     * the reason when the domain refuses. */
    async function act(
        c: Context,
        run: (viewer: HouseholdMember, now: Date) => Promise<void>,
        body: Record<string, string | File | (string | File)[]>,
        to: "inbox" | "settings" = "inbox",
    ) {
        const viewer = siteMember(c);
        const bucket = parseInboxBucket(formText(body, "bucket"));
        try {
            await run(viewer, deps.now());
        } catch (err) {
            const outcome =
                err instanceof NotificationActionError
                    ? { error: err.reason, status: statusOf(err) }
                    : refusalOf(err);
            return to === "settings"
                ? renderSettings(c, viewer, outcome)
                : renderInbox(c, viewer, bucket, outcome);
        }
        // toast: none
        return c.redirect(
            to === "settings" ? NOTIFICATIONS_SETTINGS_PATH : inboxHref(bucket),
            303,
        );
    }

    // The inbox's call goes before the guard, so the guard's viewer is the
    // view's and the page costs one api call.
    router.get(
        "/notifications",
        viewFirst(NOTIFICATIONS_VIEW, INBOX_QUERY),
        deps.auth,
        (c) =>
            renderInbox(
                c,
                siteMember(c),
                parseInboxBucket(c.req.query("bucket")),
                {
                    unseen: isUnseenLoad(c) || !isOwnNavigation(c),
                },
            ),
    );

    router.post("/notifications/:id/dismiss", deps.auth, async (c) => {
        const body = await c.req.parseBody();
        const id = c.req.param("id");
        const scope = formText(body, "scope");
        return act(
            c,
            async () => {
                if (scope !== "me" && scope !== "everyone") {
                    throw new NotificationActionError(
                        "invalid",
                        "Dismiss for me or for everyone.",
                    );
                }
                await unwrap(
                    webApi(c).POST(
                        "/api/v1/notices/notifications/{notification_id}/dismiss",
                        {
                            params: { path: { notification_id: rowId(id) } },
                            body: { scope },
                        },
                    ),
                );
            },
            body,
        );
    });

    router.post("/notifications/:id/snooze", deps.auth, async (c) => {
        const body = await c.req.parseBody();
        const id = c.req.param("id");
        const until = formText(body, "until");
        return act(
            c,
            async () => {
                if (until !== "tomorrow" && until !== "week") {
                    throw new NotificationActionError(
                        "invalid",
                        "Snooze until tomorrow, next week, or an exact time.",
                    );
                }
                await unwrap(
                    webApi(c).POST(
                        "/api/v1/notices/notifications/{notification_id}/snooze",
                        {
                            params: { path: { notification_id: rowId(id) } },
                            body: { until },
                        },
                    ),
                );
            },
            body,
        );
    });

    router.get(NOTIFICATIONS_SETTINGS_PATH, deps.auth, (c) =>
        renderSettings(c, siteMember(c)),
    );

    router.post(NOTIFICATIONS_SETTINGS_PATH, deps.auth, async (c) => {
        const body = await c.req.parseBody();
        const kind = formText(body, "kind");
        const enabled = formText(body, "enabled");
        // Only the two pages that post here may be returned to: any other
        // value goes back to the inbox, so this is never an open redirect.
        const to =
            formText(body, "return") === NOTIFICATIONS_SETTINGS_PATH
                ? "settings"
                : "inbox";
        return act(
            c,
            async () => {
                if (!isNotificationKind(kind)) {
                    throw new NotificationActionError(
                        "invalid",
                        "That is not a notification kind.",
                    );
                }
                // Allergens has no switch: whatever the post says, it stays on.
                if (!NOTIFICATION_KINDS[kind].canDisable) {
                    throw new NotificationActionError(
                        "locked",
                        "Allergen notifications can't be turned off.",
                    );
                }
                if (enabled !== "true" && enabled !== "false") {
                    throw new NotificationActionError(
                        "invalid",
                        "A preference is on or off.",
                    );
                }
                await apiNotificationPrefs.set(c, kind, enabled === "true");
            },
            body,
            to,
        );
    });

    return router;
}

export const notificationsRoutes = createNotificationsRoutes();
