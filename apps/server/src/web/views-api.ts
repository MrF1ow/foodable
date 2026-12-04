// The api's composite page reads (I8): one call per Settings page instead of a
// fan-out, each with the viewer embedded, so the api runs `viewer()` once.
//
// `viewFirst(path)` goes before a GET route's guard: it reads the page's view
// and hands its `viewer` to `resolveSiteViewer`, so the guard asks nothing of
// its own. The page's loader then reads the same view from the request
// (`apiView`), and a loader reached without it (a form's refusal rendered in
// place, after the guard's `/me`) reads it then.
import type { Context } from "hono";
import { createMiddleware } from "hono/factory";
import type { ApiSchemas } from "@foodable/contract";
import { ApiCallError, unwrap, webApi } from "./api.js";
import { siteViewerFromMe } from "./middleware.js";

type Views = {
    "/api/v1/views/settings": ApiSchemas["SettingsView"];
    "/api/v1/views/settings/goals": ApiSchemas["SettingsGoalsView"];
    "/api/v1/views/settings/ai-connections": ApiSchemas["SettingsAiConnectionsView"];
    "/api/v1/views/settings/household": ApiSchemas["SettingsHouseholdView"];
    "/api/v1/views/settings/household/invites": ApiSchemas["SettingsHouseholdInvitesView"];
};

export type ViewPath = keyof Views;
export type ViewOf<P extends ViewPath> = Views[P];

/** Settings home and every Settings page with no view of its own. */
export const SETTINGS_VIEW = "/api/v1/views/settings";
export const SETTINGS_GOALS_VIEW = "/api/v1/views/settings/goals";
export const SETTINGS_AI_VIEW = "/api/v1/views/settings/ai-connections";
export const SETTINGS_HOUSEHOLD_VIEW = "/api/v1/views/settings/household";
export const SETTINGS_INVITES_VIEW = "/api/v1/views/settings/household/invites";

declare module "hono" {
    interface ContextVariableMap {
        apiViews?: Map<ViewPath, unknown>;
    }
}

/** The page's view for this request: read once, and its viewer becomes the request's. */
export async function apiView<P extends ViewPath>(
    c: Context,
    path: P,
): Promise<ViewOf<P>> {
    const views = c.get("apiViews") ?? new Map<ViewPath, unknown>();
    const cached = views.get(path);
    if (cached !== undefined) return cached as ViewOf<P>;
    const view = (await unwrap(
        webApi(c).GET(path as typeof SETTINGS_VIEW),
    )) as ViewOf<P>;
    views.set(path, view);
    c.set("apiViews", views);
    if (c.get("siteViewer") === undefined) {
        c.set("siteViewer", await siteViewerFromMe(view.viewer));
    }
    return view;
}

/**
 * Read `path` before the route's guard, so the guard's viewer is the view's
 * and the page costs one api call. Signed out (401), the guard draws the
 * sign-in page as it would after `/me`; any other failure is the app's.
 */
export function viewFirst(path: ViewPath) {
    return createMiddleware(async (c, next) => {
        try {
            await apiView(c, path);
        } catch (err) {
            if (!(err instanceof ApiCallError) || err.status !== 401) throw err;
            c.set("siteViewer", null);
        }
        await next();
    });
}
