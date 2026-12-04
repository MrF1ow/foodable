// Settings pages read from the api (Q11): the person's profile, goals, AI
// connections and switches come from `/api/v1/...`, each page from one
// composite view with the viewer in it (I8, `views-api.ts`); the page renderers
// in `pages/v2/` are unchanged. The shell's chrome (notices, bell, pictures)
// still loads through `attention.ts` until its area moves.
import type { Context } from "hono";
import type { ApiSchemas } from "@foodable/contract";
import { now as clockNow } from "../domain/clock.js";
import { can } from "../domain/permissions.js";
import type { GoalDayOverride } from "../domain/insights.js";
import type { NutritionGoals } from "../db/nutrition.js";
import type { HouseholdMember } from "../household.js";
import {
    alcoholUnit,
    hiddenNutrients,
    profileTimezone,
    type ApiProfile,
} from "../view/profile.js";
import { unwrap, webApi } from "./api.js";
import {
    loadViewerNotices,
    viewerChromeWithAttention,
    type AppChromeBase,
} from "./attention.js";
import { createHouseholdFormHtml, forbiddenDashboardHtml } from "./gates.js";
import {
    memberOf,
    resolveSiteViewer,
    viewerMay,
    type SiteViewer,
} from "./middleware.js";
import { renderSettingsAccountV2Page } from "./pages/v2/settings-account.js";
import {
    agentActivityRows,
    renderSettingsAiV2Page,
    resolveAppFilter,
} from "./pages/v2/settings-ai.js";
import { renderSettingsGoalsV2Page } from "./pages/v2/settings-goals.js";
import type {
    GoalsFormDraft,
    GoalsFormField,
} from "./pages/v2/settings-goals-form.js";
import { renderSettingsHelpV2Page } from "./pages/v2/settings-help.js";
import { renderSettingsFlagsPage } from "./pages/v2/settings-flags.js";
import { renderSettingsHomeV2Page } from "./pages/v2/settings-home.js";
import { renderSettingsNutrientsV2Page } from "./pages/v2/settings-nutrients.js";
import { renderSettingsTimezoneV2Page } from "./pages/v2/settings-account-timezone.js";
import { renderSettingsUnitsV2Page } from "./pages/v2/settings-units.js";
import {
    apiView,
    SETTINGS_AI_VIEW,
    SETTINGS_GOALS_VIEW,
    SETTINGS_VIEW,
    type ViewOf,
    type ViewPath,
} from "./views-api.js";

export type SettingsPage = { status: 200 | 403; html: string };

type Base = {
    viewer: SiteViewer;
    member: HouseholdMember;
    profile: ApiProfile;
    chrome: AppChromeBase;
};

/**
 * Without a household: the create-household form when the api grants
 * `household.create` (its sign-up policy), the no-household gate otherwise.
 */
export function noHouseholdPage(viewer: SiteViewer | null): SettingsPage {
    return viewer && viewerMay(viewer, "household.create")
        ? { status: 200, html: createHouseholdFormHtml() }
        : { status: 403, html: forbiddenDashboardHtml() };
}

type PageOf<P extends ViewPath> = NonNullable<ViewOf<P>["page"]>;

/**
 * The signed-in member, their profile, the shell and the rest of the page,
 * from the page's view; a gate page without a household.
 */
export async function viewBase<P extends ViewPath>(
    c: Context,
    path: P,
    opts: { notices?: boolean } = {},
): Promise<(Base & { page: PageOf<P> }) | SettingsPage> {
    const view = await apiView(c, path);
    const viewer = await resolveSiteViewer(c);
    const member = viewer ? memberOf(viewer) : null;
    const page = view.page as PageOf<P> | null | undefined;
    if (!viewer || !member || !page) return noHouseholdPage(viewer);
    const profile = page.profile;
    const notices = opts.notices ? await loadViewerNotices(member) : undefined;
    const chrome = await viewerChromeWithAttention(profile, member, notices);
    return { viewer, member, profile, chrome, page };
}

/** The signed-in member, their profile and the shell; a gate page without a household. */
function settingsBase(c: Context): Promise<Base | SettingsPage> {
    return viewBase(c, SETTINGS_VIEW);
}

/** The signed-in person's own settings. */
export function apiProfile(c: Context): Promise<ApiProfile> {
    return unwrap(webApi(c).GET("/api/v1/profile/profiles/me"));
}

export async function settingsHomePage(
    c: Context,
    opts: { error?: string } = {},
): Promise<SettingsPage> {
    const base = await settingsBase(c);
    if ("html" in base) return base;
    return {
        status: 200,
        html: renderSettingsHomeV2Page({
            chrome: base.chrome,
            displayName: base.member.displayName,
            email: base.viewer.email ?? "",
            storedTheme: base.profile.theme ?? null,
            error: opts.error,
            mayManageFlags: viewerMay(base.viewer, "flags.manage"),
        }),
    };
}

export async function settingsAccountPage(
    c: Context,
    opts: { error?: string; backHref?: string; openSheetId?: string } = {},
): Promise<SettingsPage> {
    const base = await settingsBase(c);
    if ("html" in base) return base;
    const userId = base.member.userId;
    return {
        status: 200,
        html: renderSettingsAccountV2Page({
            chrome: base.chrome,
            backHref: opts.backHref ?? "/",
            displayName: base.member.displayName,
            email: base.viewer.email,
            timezone: base.profile.timezone ?? "",
            error: opts.error,
            openSheetId: opts.openSheetId,
            photo: {
                userId,
                version:
                    base.chrome.identity?.avatarVersions?.get(userId) ?? null,
            },
        }),
    };
}

export async function settingsTimezonePage(
    c: Context,
    opts: { error?: string; backHref?: string; q?: string } = {},
): Promise<SettingsPage> {
    const base = await settingsBase(c);
    if ("html" in base) return base;
    return {
        status: 200,
        html: renderSettingsTimezoneV2Page({
            chrome: base.chrome,
            backHref: opts.backHref ?? "/",
            timezone: base.profile.timezone ?? "",
            query: opts.q,
            error: opts.error,
        }),
    };
}

export async function settingsUnitsPage(
    c: Context,
    opts: { error?: string } = {},
): Promise<SettingsPage> {
    const base = await settingsBase(c);
    if ("html" in base) return base;
    return {
        status: 200,
        html: renderSettingsUnitsV2Page({
            chrome: base.chrome,
            weightUnit: base.profile.preferred_weight_unit ?? "",
            drinkUnit: base.profile.preferred_drink_unit ?? "",
            error: opts.error,
        }),
    };
}

export async function settingsNutrientsPage(
    c: Context,
    opts: { error?: string } = {},
): Promise<SettingsPage> {
    const base = await settingsBase(c);
    if ("html" in base) return base;
    return {
        status: 200,
        html: renderSettingsNutrientsV2Page({
            chrome: base.chrome,
            hidden: hiddenNutrients(base.profile),
            alcoholTrackingEnabled: base.profile.alcohol_tracking_enabled,
            error: opts.error,
        }),
    };
}

type ApiGoals = ApiSchemas["Goals"];

/** The api's standing goals in the shape the goals form reads. */
export function goalsOf(
    userId: string,
    goals: ApiGoals | null | undefined,
): NutritionGoals | null {
    // The page reads neither the owner nor when the row last changed.
    return goals ? { user_id: userId, updated_at: "", ...goals } : null;
}

/** The standing goals and the day the api says is today for the person. */
export async function apiGoals(
    c: Context,
    userId: string,
): Promise<{ goals: NutritionGoals | null; today: string }> {
    const view = await unwrap(webApi(c).GET("/api/v1/goals/daily-goals/me"));
    return { goals: goalsOf(userId, view.goals), today: view.date };
}

export async function settingsGoalsPage(
    c: Context,
    opts: {
        error?: string;
        draft?: GoalsFormDraft;
        invalid?: readonly GoalsFormField[];
    } = {},
): Promise<SettingsPage> {
    const base = await viewBase(c, SETTINGS_GOALS_VIEW);
    if ("html" in base) return base;
    const goals = goalsOf(base.member.userId, base.page.goals.goals);
    const today = base.page.goals.date;
    const days = base.page.days;
    return {
        status: 200,
        html: renderSettingsGoalsV2Page({
            chrome: base.chrome,
            goals,
            today,
            weightUnit: base.profile.preferred_weight_unit ?? "kg",
            alcohol: alcoholUnit(base.profile),
            // The form edits the standing goals; a day's override is listed apart.
            days: days.filter((d) => d.date >= today) as GoalDayOverride[],
            draft: opts.draft,
            error: opts.error,
            invalid: opts.invalid,
        }),
    };
}

export async function settingsAiPage(
    c: Context,
    opts: { mcpUrl: string; error?: string; app?: string },
): Promise<SettingsPage> {
    const base = await viewBase(c, SETTINGS_AI_VIEW);
    if ("html" in base) return base;
    const { viewer, member, profile } = base;
    const isOwner = viewerMay(viewer, "agents.household_switch");
    const timezone = profileTimezone(profile);
    const now = clockNow();
    const {
        connections: connected,
        permissions,
        actions: activity,
        members: directory,
    } = base.page;
    const connections = connected.connections.map((row) => ({
        clientId: row.client_id ?? null,
        clientName: row.client_name ?? null,
        firstConnectedAt: new Date(row.first_connected_at),
        lastUsedAt: row.last_used_at ? new Date(row.last_used_at) : null,
    }));
    const members = directory.members.map((m) => ({
        userId: m.user_id,
        displayName: m.display_name,
        role: m.role,
    }));
    const allowed = permissions.household_allowed;
    return {
        status: 200,
        html: renderSettingsAiV2Page({
            chrome: base.chrome,
            connections,
            destructive: { allowed, canChange: isOwner },
            personal: {
                canDelete: permissions.member_allowed,
                // The owner turned it off themselves, so only others are told who did.
                householdOffBy:
                    allowed || isOwner
                        ? null
                        : (members.find(
                              (m) => can(m, "household.owner_only").ok,
                          )?.displayName ?? ""),
            },
            showCards: profile.widgets_enabled,
            activity: agentActivityRows(
                activity.actions.map((a) => ({
                    id: a.id,
                    householdId: member.householdId,
                    memberId: a.member_id ?? null,
                    connection: a.connection,
                    tool: a.tool,
                    summary: a.summary,
                    createdAt: a.created_at,
                    undoExpiresAt: a.undo_expires_at,
                    undoneAt: a.undone_at ?? null,
                    canUndo: a.can_undo,
                })),
                {
                    viewerUserId: member.userId,
                    isOwner: viewerMay(viewer, "agents.undo_any"),
                    names: new Map(
                        members.map((m) => [m.userId, m.displayName]),
                    ),
                    undoAnyIds: new Set(
                        members
                            .filter((m) => can(m, "agents.undo_any").ok)
                            .map((m) => m.userId),
                    ),
                    now,
                    timezone,
                },
            ),
            // Only narrows the list this viewer already sees.
            appFilter: resolveAppFilter(opts.app, connections),
            now,
            timezone,
            mcpUrl: opts.mcpUrl,
            error: opts.error,
        }),
    };
}

export async function settingsHelpPage(
    c: Context,
    opts: { q?: string } = {},
): Promise<SettingsPage> {
    const base = await settingsBase(c);
    if ("html" in base) return base;
    return {
        status: 200,
        html: renderSettingsHelpV2Page({ chrome: base.chrome, query: opts.q }),
    };
}

/** Settings › Flags: every flag with its value for the household (owner only). */
export async function settingsFlagsPage(
    c: Context,
    opts: { error?: string } = {},
): Promise<SettingsPage> {
    const base = await settingsBase(c);
    if ("html" in base) return base;
    const listed = await unwrap(webApi(c).GET("/api/v1/flags"));
    return {
        status: 200,
        html: renderSettingsFlagsPage({
            chrome: base.chrome,
            flags: listed.flags.map((f) => ({
                name: f.name,
                why: f.why,
                kind: f.kind,
                value: f.value,
                isSet: f.is_set,
                setByEnvironment: f.set_by_environment,
            })),
            error: opts.error,
        }),
    };
}
