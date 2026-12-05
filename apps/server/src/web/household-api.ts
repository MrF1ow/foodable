// Settings › Household read from the api (Q11): the household's settings, its
// members, one member, the readers page, the invites and the freshly rotated
// token. Household and Invites are one composite view each (I8); the others
// take the viewer and their profile from the Settings view. Shared links and
// blocked links are still read through the TS stores until their areas move.
import type { Context } from "hono";
import type { ApiSchemas } from "@foodable/contract";
import { listAllRefusalHosts } from "./loaders.js";
import { recipeFetchMemory } from "../db/fetch-memory.js";
import type { HouseholdInvite } from "../db/invites.js";
import {
    canManageHousehold,
    checkManagedMember,
    dashboardAccess,
    type HouseholdMember,
    type MemberRole,
    type RestockPreferences,
} from "../household.js";
import type { SocialReaderId } from "../copy/social-readers.js";
import { unwrap, webApi, ApiCallError } from "./api.js";
import { notAllowedHtml, notFoundHtml } from "./gates.js";
import { viewerMay } from "./middleware.js";
import { loadSharedLinkRows, ownerFirst } from "./loaders.js";
import { renderSettingsHouseholdV2Page } from "./pages/v2/settings-household.js";
import { renderHouseholdInvitesPage } from "./pages/v2/settings-household-invites.js";
import { renderHouseholdTokenPage } from "./pages/v2/settings-household-token.js";
import { renderSettingsMemberV2Page } from "./pages/v2/settings-member.js";
import { renderSettingsReadersV2Page } from "./pages/v2/settings-readers.js";
import { renderSettingsTimezoneV2Page } from "./pages/v2/settings-account-timezone.js";
import { renderSettingsRestockV2Page } from "./pages/v2/settings-restock.js";
import { viewBase, type SettingsPage } from "./settings-api.js";
import {
    SETTINGS_HOUSEHOLD_VIEW,
    SETTINGS_INVITES_VIEW,
    SETTINGS_VIEW,
} from "./views-api.js";

type ApiHousehold = ApiSchemas["HouseholdSettings"];

/** The member, their profile and the shell, with the household's notices. */
function householdBase(c: Context) {
    return viewBase(c, SETTINGS_VIEW, { notices: true });
}

type ApiMember = ApiSchemas["MemberDirectory"]["members"][number];

/** The api's member directory as the TS pages read it. */
function membersOf(
    directory: readonly ApiMember[],
    householdId: string,
): (HouseholdMember & { lastSeenAt: string | null })[] {
    return directory.map((m) => ({
        householdId,
        userId: m.user_id,
        role: m.role as MemberRole,
        displayName: m.display_name,
        lastSeenAt: m.last_seen_at ?? null,
    }));
}

/** The household's settings: name, zone, readers, restock, location. */
export function apiHousehold(c: Context): Promise<ApiHousehold> {
    return unwrap(webApi(c).GET("/api/v1/household/settings"));
}

/** The household's members, as the TS pages read them. */
export async function apiMembers(
    c: Context,
    householdId: string,
): Promise<(HouseholdMember & { lastSeenAt: string | null })[]> {
    const directory = await unwrap(webApi(c).GET("/api/v1/household/members"));
    return membersOf(directory.members, householdId);
}

/** The household's restock preferences in the shape its page reads. */
function restockOf(settings: ApiHousehold): RestockPreferences {
    return {
        enabled: settings.restock_enabled,
        weekday: settings.restock_weekday as RestockPreferences["weekday"],
        time: settings.restock_time,
        lastRunOn: settings.restock_last_run_on ?? null,
        lastRunAdded: settings.restock_last_run_added ?? null,
    };
}

export async function householdSettingsPage(
    c: Context,
    opts: { error?: string; openModalId?: string } = {},
): Promise<SettingsPage> {
    const base = await viewBase(c, SETTINGS_HOUSEHOLD_VIEW, { notices: true });
    if ("html" in base) return base;
    const { member } = base;
    const householdId = member.householdId;
    const { settings, store_count: stores, place_count: places } = base.page;
    const listed = membersOf(base.page.members.members, householdId);
    const members = ownerFirst(listed.map(({ lastSeenAt: _seen, ...m }) => m));
    // No catch: the Shared links row counts them, and the page behind it is the
    // only place on the web to revoke a public link, so a failed read must fail
    // the page, not hide it. With `mcp-share-links` off there are no links to
    // list and no row.
    const sharedLinks = base.chrome.flags.mcpShareLinks
        ? await loadSharedLinkRows(householdId, members)
        : undefined;
    return {
        status: 200,
        html: renderSettingsHouseholdV2Page({
            chrome: base.chrome,
            householdName: settings.name,
            members,
            storeCount: stores,
            placeCount: places,
            pluralsSameFood: settings.plurals_same_food,
            isOwner: viewerMay(base.viewer, "household.owner_only"),
            canManage: canManageHousehold(member),
            canInvite: viewerMay(base.viewer, "member.manage"),
            viewerUserId: member.userId,
            error: opts.error,
            openModalId: opts.openModalId,
            socialReaders: settings.preferences.social_readers,
            location: settings.location ?? null,
            householdTimezone: settings.timezone ?? null,
            effectiveTimezone: settings.effective_timezone,
            effectiveTimezoneDefaulted: settings.timezone_defaulted,
            restock: restockOf(settings),
            sharedLinks,
        }),
    };
}

/** Settings › Household › Time zone: the household's zone, for a manager. */
export async function householdTimezonePage(
    c: Context,
    opts: { error?: string; q?: string } = {},
): Promise<SettingsPage> {
    const base = await householdBase(c);
    if ("html" in base) return base;
    if (!canManageHousehold(base.member)) {
        return { status: 403, html: notAllowedHtml() };
    }
    const settings = await apiHousehold(c);
    return {
        status: 200,
        html: renderSettingsTimezoneV2Page({
            chrome: base.chrome,
            household: true,
            backHref: "/settings/household",
            timezone: settings.timezone ?? "",
            query: opts.q,
            error: opts.error,
        }),
    };
}

/** Settings › Household › Restock: open to every member; owners and admins change it. */
export async function householdRestockPage(
    c: Context,
    opts: { error?: string } = {},
): Promise<SettingsPage> {
    const base = await householdBase(c);
    if ("html" in base) return base;
    const settings = await apiHousehold(c);
    return {
        status: 200,
        html: renderSettingsRestockV2Page({
            chrome: base.chrome,
            restock: restockOf(settings),
            canManage: canManageHousehold(base.member),
            error: opts.error,
        }),
    };
}

export async function householdReadersPage(
    c: Context,
    opts: { error?: string; confirmReader?: SocialReaderId } = {},
): Promise<SettingsPage> {
    const base = await householdBase(c);
    if ("html" in base) return base;
    const { member } = base;
    const [settings, blocked] = await Promise.all([
        apiHousehold(c),
        listAllRefusalHosts(recipeFetchMemory(), member.householdId),
    ]);
    return {
        status: 200,
        html: renderSettingsReadersV2Page({
            chrome: base.chrome,
            socialReaders: settings.preferences.social_readers,
            blockedCount: blocked.length,
            isOwner: viewerMay(base.viewer, "household.recipe_link_readers"),
            canManage: canManageHousehold(member),
            error: opts.error,
            confirmReader: opts.confirmReader,
        }),
    };
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export async function householdMemberPage(
    c: Context,
    memberUserId: string,
    opts: { error?: string } = {},
): Promise<{ status: 200 | 403 | 404; html: string }> {
    const base = await householdBase(c);
    if ("html" in base) return base;
    const { member: viewer, profile } = base;
    // A non-uuid id names no member.
    if (!UUID.test(memberUserId)) {
        return { status: 404, html: notFoundHtml() };
    }
    let found: ApiSchemas["MemberDetail"];
    try {
        found = await unwrap(
            webApi(c).GET("/api/v1/household/members/{user_id}", {
                params: { path: { user_id: memberUserId } },
            }),
        );
    } catch (err) {
        // Someone outside this household reads as not allowed, as before.
        if (
            err instanceof ApiCallError &&
            (err.status === 404 || err.status === 403)
        ) {
            return { status: 403, html: notAllowedHtml() };
        }
        throw err;
    }
    const target: HouseholdMember = {
        householdId: viewer.householdId,
        userId: found.user_id,
        role: found.role as MemberRole,
        displayName: found.display_name,
    };
    const access = dashboardAccess(viewer, target);
    if (!access.ok) {
        return { status: 403, html: notAllowedHtml() };
    }
    const todayHref =
        access.subject.userId === viewer.userId
            ? "/"
            : `/?member=${encodeURIComponent(access.subject.userId)}`;
    // What the viewer may do to this person, decided as the routes decide it.
    const manage = {
        role: checkManagedMember(viewer, target, "role").ok,
        transfer: checkManagedMember(viewer, target, "transfer").ok,
        remove: checkManagedMember(viewer, target, "remove").ok,
    };
    return {
        status: 200,
        html: renderSettingsMemberV2Page({
            chrome: base.chrome,
            member: target,
            viewer,
            todayHref,
            error: opts.error,
            manage,
            lastSeen: found.last_seen_at ? new Date(found.last_seen_at) : null,
            timezone: profile.timezone ?? "UTC",
        }),
    };
}

/** The page that shows a freshly rotated household token (owner only, once). */
export async function householdTokenPage(
    c: Context,
    token: string,
): Promise<SettingsPage> {
    const base = await householdBase(c);
    if ("html" in base) return base;
    return {
        status: 200,
        html: renderHouseholdTokenPage({ chrome: base.chrome, token }),
    };
}

export async function householdInvitesPage(
    c: Context,
    backHref: string,
    opts?: { createdCode?: string; error?: string },
): Promise<SettingsPage> {
    const base = await viewBase(c, SETTINGS_INVITES_VIEW, { notices: true });
    if ("html" in base) return base;
    const { settings, invites: listed } = base.page;
    if (!viewerMay(base.viewer, "member.manage") || !listed) {
        return { status: 403, html: notAllowedHtml() };
    }
    const householdId = base.member.householdId;
    const invites: HouseholdInvite[] = listed.invites.map((i) => ({
        id: i.id,
        householdId,
        createdBy: i.created_by ?? null,
        createdAt: i.created_at,
        expiresAt: i.expires_at,
        usedAt: i.used_at ?? null,
        usedBy: i.used_by ?? null,
    }));
    return {
        status: 200,
        html: renderHouseholdInvitesPage({
            chrome: base.chrome,
            flags: base.viewer.flags,
            backHref,
            member: base.member,
            invites,
            timezone: settings.effective_timezone,
            createdCode: opts?.createdCode,
            error: opts?.error,
        }),
    };
}
