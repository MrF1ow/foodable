// Who is asking, as the api says (Q11, Q42, Q43, Q68).
//
// The web keeps no session of its own: it forwards the browser's cookie to
// `GET /api/v1/me` and takes the person, their household, role, allowed actions
// and ui flags from the answer. No live session is the sign-in page; a person
// with no household is the create-household or no-household gate; a role or an
// action the api does not grant is the Not allowed gate. The web decides none
// of it.
//
// The areas still on the TS backend (P16-P18 rewire them) keep running their
// queries as this person: the middleware still opens the TS actor scope for
// the identity the api returned.
import { AsyncLocalStorage } from "node:async_hooks";
import type { Context } from "hono";
import { createMiddleware } from "hono/factory";
import {
    actorFromAuthContext,
    withActor,
    withSiteMembershipPeek,
} from "../db/actor.js";
import {
    requireManager as managerCheck,
    requireOwner as ownerCheck,
    type HouseholdMember,
    type MemberRole,
} from "../household.js";
import type { ApiSchemas } from "@foodable/contract";
import type { Action } from "../domain/permissions.js";
import { ApiCallError, unwrap, webApi } from "./api.js";
import { siteLoginPage } from "./login.js";
import { forbiddenDashboardHtml, notAllowedHtml } from "./gates.js";
import {
    isViewerFlagOn,
    loadViewerFlags,
    type ViewerFlags,
} from "../viewer-flags.js";
import { buildFlagContext, type FlagContext, type FlagName } from "../flags.js";
import { useRequestFlagSource } from "../flag-pins.js";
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

/**
 * A kill switch a TS path checks inside a signed-in request (food lookups,
 * the recipe link reader) is the api's value for the viewer's household, so
 * the owner's Settings › Flags switch rules it (council C301). Another
 * household's context, or no request, keeps the TS reader.
 */
export function viewerFlagValue(
    flag: FlagName,
    ctx: FlagContext,
): boolean | undefined {
    const viewer = currentSiteViewer();
    if (!viewer?.householdId || ctx.household_id !== viewer.householdId) {
        return undefined;
    }
    return isViewerFlagOn(viewer.flags, flag);
}

useRequestFlagSource(viewerFlagValue);

type ApiMe = ApiSchemas["Me"];

/** The viewer the api's `/me` answer names (also embedded in every page view, I8). */
export async function siteViewerFromMe(me: ApiMe): Promise<SiteViewer> {
    const role = (me.role as MemberRole | null) ?? null;
    const member: HouseholdMember | null =
        me.household && role
            ? {
                  householdId: me.household.id,
                  userId: me.user.id,
                  role,
                  displayName: me.user.display_name ?? "",
              }
            : null;
    // Every flag is the api's: the ui-scope ones, and the api-scope ones the
    // TS-served areas still read (P15-P18). `base` only fills a flag the api
    // did not send.
    const base = await loadViewerFlags(
        buildFlagContext({
            auth: { kind: "user", userId: me.user.id },
            member,
        }),
    );
    return {
        userId: me.user.id,
        email: me.user.email ?? null,
        displayName: me.user.display_name ?? null,
        householdId: me.household?.id ?? null,
        householdName: me.household?.name ?? null,
        role,
        allowedActions: new Set(me.allowed_actions),
        flags: viewerFlagsFromApi({ ...me.flags.api, ...me.flags.ui }, base),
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
        found = await siteViewerFromMe(
            await unwrap(webApi(c).GET("/api/v1/me")),
        );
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
        // The routes P16-P18 rewire still query as this person through the TS db.
        return viewerScope.run(viewer, () =>
            withActor(
                actorFromAuthContext(
                    { kind: "user", userId: viewer.userId },
                    member?.householdId ?? null,
                ),
                () => withSiteMembershipPeek(member, () => next()),
            ),
        );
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
