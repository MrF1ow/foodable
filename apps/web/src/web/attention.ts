// The shell around every page (sidebar, bell, Household badge) and the
// household's open notices, from one api read: `GET /api/v1/views/app-pages/shell`.
// That read also brings the household's stored notifications up to date from
// the same notices (the api's `try_sync_household`), as the page load did in TS.
import type { Context } from "hono";
import type { ApiSchemas } from "@foodable/contract";
import type { HouseholdMember } from "../view/lib/household.js";
import type { Notice } from "../view/lib/notices.js";
import { defaultViewerFlags, type ViewerFlags } from "../view/lib/flags.js";
import type { ShellIdentity, ViewerChrome } from "./shell.js";
import { validateTz } from "../view/lib/tz.js";
import { resolveTheme } from "./shell.js";
import { currentSiteViewer } from "./middleware.js";
import { apiView, knownView, SHELL_VIEW, type ViewOf } from "./views-api.js";

export type AppChromeBase = ViewerChrome & {
    flags: ViewerFlags;
    /** The shell's sidebar and account chip. */
    identity?: ShellIdentity;
    v2Timezone?: string;
    v2LogSheet?: Omit<
        import("./pages/v2/log-sheet.js").RenderLogSheetsOpts,
        "timezone"
    >;
    /** Open `food.possible_duplicate` notices (Household sub-nav badge). */
    householdPossibleDuplicates?: number;
    /** The bell's dot: the viewer has a notification they have not seen. */
    notificationsUnread?: boolean;
};

type ShellPage = ApiSchemas["ShellPage"];

/** The household's open notices as the page shows them (none dismissed, no
 *  Allergens conditions), and how many possible duplicate pairs are open. */
export type PageNotices = {
    notices: Notice[];
    possibleDuplicatePairs: number;
    /** The household's day and timezone the notices were counted on. */
    today: string;
    timezone: string;
};

/** A notice as the api sends it, as the pages read it (no `recipeId: null`). */
function noticeOf(wire: ApiSchemas["PageNotice"]): Notice {
    const subject = (
        wire.subject.recipeId != null
            ? {
                  kind: wire.subject.kind,
                  id: wire.subject.id,
                  recipeId: wire.subject.recipeId,
              }
            : { kind: wire.subject.kind, id: wire.subject.id }
    ) as Notice["subject"];
    const params: Notice["params"] = {};
    for (const [key, value] of Object.entries(wire.params)) {
        if (value != null) params[key] = value;
    }
    return {
        code: wire.code as Notice["code"],
        severity: wire.severity as Notice["severity"],
        subject,
        related: wire.related.map((r) => ({
            kind: r.kind as Notice["related"][number]["kind"],
            id: r.id,
            name: r.name,
        })),
        params,
    };
}

/**
 * Start this request's shell read now, beside the page's own view, instead of
 * after it: the shell needs nothing the view answers, and `shellPage` later
 * awaits this same read (`apiView` keeps one per request). A failure surfaces
 * where the page awaits it; started and never awaited (a gate page), it is
 * dropped quietly.
 */
export function startShell(c: Context): void {
    apiView(c, SHELL_VIEW).catch(() => undefined);
}

/** The shell another call of this request answered (the inbox's), so the page's
 * chrome does not ask for it again. */
export function knownShell(c: Context, view: ViewOf<typeof SHELL_VIEW>): void {
    knownView(c, SHELL_VIEW, view);
}

/** This request's shell read (once per request); null without a household. */
export async function shellPage(c: Context): Promise<ShellPage | null> {
    return (await apiView(c, SHELL_VIEW)).page ?? null;
}

/** The household's open notices for this request's page. */
export async function pageNotices(c: Context): Promise<PageNotices> {
    const page = await shellPage(c);
    return {
        notices: (page?.notices ?? []).map(noticeOf),
        possibleDuplicatePairs: page?.possible_duplicate_pairs ?? 0,
        today: page?.today ?? new Date().toISOString().slice(0, 10),
        timezone: page?.timezone ?? "UTC",
    };
}

export async function viewerChromeWithAttention(
    c: Context,
    profile: { theme?: string | null; timezone?: string | null } | null,
    viewer: HouseholdMember,
): Promise<AppChromeBase> {
    const [flags, page] = await Promise.all([
        viewerFlagsFor(viewer),
        shellPage(c),
    ]);
    const avatarVersions = new Map<string, Date>(
        Object.entries(page?.avatar_versions ?? {}).map(([id, at]) => [
            id,
            new Date(at.replace(" ", "T")),
        ]),
    );
    const identity: ShellIdentity = {
        viewerUserId: viewer.userId,
        viewerName: viewer.displayName,
        viewerRole: viewer.role,
        householdName: page?.household_name ?? "",
        memberCount: page?.member_count ?? 0,
        avatarVersions,
    };
    const tz =
        profile?.timezone && validateTz(profile.timezone)
            ? profile.timezone
            : "UTC";
    return {
        theme: resolveTheme(profile?.theme),
        householdPossibleDuplicates: (page?.notices ?? []).filter(
            (n) => n.code === "food.possible_duplicate",
        ).length,
        flags,
        v2Timezone: tz,
        identity,
        notificationsUnread: page?.notifications_unread ?? false,
    };
}

/** The viewer's flags. Pure (no query), so the Settings routes, which do not
 *  load notices, can ask for them without touching the database. */
export function viewerFlagsFor(viewer: HouseholdMember): Promise<ViewerFlags> {
    // A signed-in request: the flags the api evaluated for this person (Q17).
    const site = currentSiteViewer();
    if (site && site.userId === viewer.userId) {
        return Promise.resolve(site.flags);
    }
    return Promise.resolve(defaultViewerFlags());
}
