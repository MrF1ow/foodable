// Who is asking, as the api says (Q11, Q42, Q43, Q68).
//
// The web keeps no session of its own: it forwards the browser's cookie to
// `GET /api/v1/me` and takes the person, their household, role, allowed actions
// and ui flags from the answer. No live session is the sign-in page; a person
// with no household is the create-household or no-household gate; a role or an
// action the api does not grant is the Not allowed gate. The web decides none
// of it.
import { AsyncLocalStorage } from "node:async_hooks";
import type { Context } from "hono";
import { createMiddleware } from "hono/factory";
import {
    requireManager as managerCheck,
    requireOwner as ownerCheck,
    type HouseholdMember,
    type MemberRole,
} from "../view/lib/household.js";
import type { ApiSchemas } from "@foodable/contract";
import type { Action } from "../view/lib/permissions.js";
import { ApiCallError, unwrap, webApi } from "./api.js";
import { siteLoginPage } from "./login.js";
import { forbiddenDashboardHtml, notAllowedHtml } from "./gates.js";
import type { ViewerFlags } from "../view/lib/flags.js";
import { viewerFlagsFromApi } from "../view/viewer-flags.js";

/** The signed-in person, as `GET /api/v1/me` answered for this request. */
export type SiteViewer = {
    userId: string;
    email: string | null;
    /** Their name in the household; null without one. */
    displayName: string | null;
    householdId: string | null;
    householdName: string | null;
    role: MemberRole | null;
    /** What the api lets them do (`can()` for their role). */
    allowedActions: ReadonlySet<string>;
    /** The ui-scope flags the api evaluated for them. */
    flags: ViewerFlags;
};

declare module "hono" {
    interface ContextVariableMap {
        userId: string;
        member: HouseholdMember | null;
        siteViewer?: SiteViewer | null;
    }
}

// The viewer of the request being handled, for shared code that is not handed
// the context (the shell's flags).
const viewerScope = new AsyncLocalStorage<SiteViewer>();

/** The signed-in viewer of the request being handled, inside a site guard. */
export function currentSiteViewer(): SiteViewer | undefined {
    return viewerScope.getStore();
}

type ApiMe = ApiSchemas["Me"];

/** The viewer the api's `/me` answer names (also embedded in every page view, I8). */
export function siteViewerFromMe(me: ApiMe): SiteViewer {
    const role = (me.role as MemberRole | null) ?? null;
    // Every flag is the api's, its ui and api scopes together.
    return {
        userId: me.user.id,
        email: me.user.email ?? null,
        displayName: me.user.display_name ?? null,
        householdId: me.household?.id ?? null,
        householdName: me.household?.name ?? null,
        role,
        allowedActions: new Set(me.allowed_actions),
        flags: viewerFlagsFromApi({ ...me.flags.api, ...me.flags.ui }),
    };
}

/**
 * Who is asking, once per request: the viewer a page's view already brought
 * (`viewFirst`), else `GET /api/v1/me`; null when nobody is signed in.
 */
export async function resolveSiteViewer(
    c: Context,
): Promise<SiteViewer | null> {
    const cached = c.get("siteViewer");
    if (cached !== undefined) return cached;
    let found: SiteViewer | null = null;
    try {
        found = siteViewerFromMe(await unwrap(webApi(c).GET("/api/v1/me")));
    } catch (err) {
        if (!(err instanceof ApiCallError) || err.status !== 401) throw err;
    }
    c.set("siteViewer", found);
    return found;
}

/** The viewer as a household member, or null without a household. */
export function memberOf(viewer: SiteViewer): HouseholdMember | null {
    if (!viewer.householdId || !viewer.role) return null;
    return {
        householdId: viewer.householdId,
        userId: viewer.userId,
        role: viewer.role,
        displayName: viewer.displayName ?? "",
    };
}

/** The viewer this request's guard resolved. */
export function siteViewer(c: Context): SiteViewer {
    const viewer = c.get("siteViewer");
    if (viewer == null) {
        throw new Error("web: a site guard must run first");
    }
    return viewer;
}

export function siteMember(c: Context): HouseholdMember {
    const member = c.get("member");
    if (member == null) {
        throw new Error(
            "web: requireMember/requireManager/requireOwner must run first",
        );
    }
    return member;
}

/** The api granted this viewer `action`. */
export function viewerMay(
    viewer: SiteViewer,
    action: Action | string,
): boolean {
    return viewer.allowedActions.has(action);
}

/** The 403 for a refusal: the no-household gate without a household, Not allowed for a member. */
export function refusalFor(viewer: SiteViewer | null): string {
    return viewer?.householdId ? notAllowedHtml() : forbiddenDashboardHtml();
}

type Gate = (viewer: SiteViewer) => boolean;

/** Signs the request in through the api, checks `gate`, then runs the route as that person. */
function guard(gate: Gate, refuse: (viewer: SiteViewer) => string) {
    return createMiddleware(async (c, next) => {
        const viewer = await resolveSiteViewer(c);
        if (!viewer) return siteLoginPage(c);
        if (!gate(viewer)) return c.html(refuse(viewer), 403);
        c.set("userId", viewer.userId);
        const member = memberOf(viewer);
        c.set("member", member);
        return viewerScope.run(viewer, () => next());
    });
}

/** Signed in; a household is not required (the page says what to do without one). */
export const requireSiteUser = guard(
    () => true,
    () => forbiddenDashboardHtml(),
);

/** A household member. */
export const requireMember = guard(
    (v) => v.householdId != null,
    () => forbiddenDashboardHtml(),
);

/** The household's owner. */
export const requireOwner = guard(
    (v) => ownerCheck(memberOf(v)).ok,
    refusalFor,
);

/** Owner or admin. */
export const requireManager = guard(
    (v) => managerCheck(memberOf(v)).ok,
    refusalFor,
);

/** Whoever the api grants `action`: the page asks the same, so the page and its POST cannot disagree. */
export function requireAction(action: Action | string) {
    return guard(
        (v) => v.householdId != null && viewerMay(v, action),
        refusalFor,
    );
}
