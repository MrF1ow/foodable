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
    "/api/v1/views/kitchen-pages/fridge": ApiSchemas["KitchenFridgeView"];
    "/api/v1/views/kitchen-pages/groceries": ApiSchemas["KitchenGroceriesView"];
    "/api/v1/views/kitchen-pages/usuals": ApiSchemas["KitchenUsualsView"];
    "/api/v1/views/settings/stores": ApiSchemas["SettingsStoresView"];
    "/api/v1/views/settings/places": ApiSchemas["SettingsPlacesView"];
    "/api/v1/views/settings/saved": ApiSchemas["SettingsSavedView"];
    "/api/v1/views/settings/possible-duplicates": ApiSchemas["SettingsDuplicatesView"];
    "/api/v1/views/kitchen-pages/products/{food_id}": ApiSchemas["KitchenProductView"];
    "/api/v1/views/recipe-pages/list": ApiSchemas["RecipeListView"];
    "/api/v1/views/recipe-pages/recipes/{recipe_id}": ApiSchemas["RecipePageView"];
    "/api/v1/views/recipe-pages/week": ApiSchemas["RecipeWeekView"];
    "/api/v1/views/settings/shared-links": ApiSchemas["SettingsSharedLinksView"];
    "/api/v1/views/app-pages/shell": ApiSchemas["ShellView"];
    "/api/v1/views/log-pages/today": ApiSchemas["TodayView"];
    "/api/v1/views/settings/score": ApiSchemas["SettingsScoreView"];
    "/api/v1/views/trends": ApiSchemas["TrendsView"];
    "/api/v1/views/notifications": ApiSchemas["NotificationsView"];
};

export type ViewPath = keyof Views;
export type ViewOf<P extends ViewPath> = Views[P];

/** Settings home and every Settings page with no view of its own. */
export const SETTINGS_VIEW = "/api/v1/views/settings";
export const SETTINGS_GOALS_VIEW = "/api/v1/views/settings/goals";
export const SETTINGS_AI_VIEW = "/api/v1/views/settings/ai-connections";
export const SETTINGS_HOUSEHOLD_VIEW = "/api/v1/views/settings/household";
export const SETTINGS_INVITES_VIEW = "/api/v1/views/settings/household/invites";
export const KITCHEN_FRIDGE_VIEW = "/api/v1/views/kitchen-pages/fridge";
export const KITCHEN_GROCERIES_VIEW = "/api/v1/views/kitchen-pages/groceries";
export const KITCHEN_USUALS_VIEW = "/api/v1/views/kitchen-pages/usuals";
export const SETTINGS_STORES_VIEW = "/api/v1/views/settings/stores";
export const SETTINGS_PLACES_VIEW = "/api/v1/views/settings/places";
export const SETTINGS_SAVED_VIEW = "/api/v1/views/settings/saved";
export const SETTINGS_DUPLICATES_VIEW =
    "/api/v1/views/settings/possible-duplicates";
/** A food's product page; read with `{ food_id }`. */
export const KITCHEN_PRODUCT_VIEW =
    "/api/v1/views/kitchen-pages/products/{food_id}";
/** Recipes: every recipe, the catalog, the fridge and the week. */
export const RECIPE_LIST_VIEW = "/api/v1/views/recipe-pages/list";
/** A recipe's page, compare page and cook sheet; read with `{ recipe_id }`. */
export const RECIPE_PAGE_VIEW =
    "/api/v1/views/recipe-pages/recipes/{recipe_id}";
/** This week, as Today shows it. */
export const RECIPE_WEEK_VIEW = "/api/v1/views/recipe-pages/week";
export const SETTINGS_SHARED_LINKS_VIEW = "/api/v1/views/settings/shared-links";
/** The shell around every page: the sidebar, the bell, the household's open notices. */
export const SHELL_VIEW = "/api/v1/views/app-pages/shell";
/** The Notifications inbox's rows (read after the shell view). */
export const NOTIFICATIONS_VIEW = "/api/v1/views/notifications";
/** Trends for a member; read with `{ member? }` as the query. */
export const TRENDS_VIEW = "/api/v1/views/trends";
/** Settings › Product score and its household editor. */
export const SETTINGS_SCORE_VIEW = "/api/v1/views/settings/score";
/** Today for a member and day; read with `{ member?, date? }` as the query. */
export const TODAY_VIEW = "/api/v1/views/log-pages/today";

declare module "hono" {
    interface ContextVariableMap {
        /** Each view this request read (or is reading), by path and query. */
        apiViews?: Map<string, Promise<unknown>>;
    }
}

/**
 * The page's view for this request: read once, and its viewer becomes the
 * request's. Two reads of the same view at once (the shell's notices and its
 * chrome, side by side) share the one call.
 */
export async function apiView<P extends ViewPath>(
    c: Context,
    path: P,
    /** The path's `{param}`s, for a view of one thing (a food's product page). */
    params?: Record<string, string>,
    /** The view's query (Today's member and day); an undefined value is left out. */
    query?: Record<string, string | undefined>,
): Promise<ViewOf<P>> {
    const views = c.get("apiViews") ?? new Map<string, Promise<unknown>>();
    const sent = query
        ? Object.fromEntries(
              Object.entries(query).filter(
                  (entry): entry is [string, string] => entry[1] !== undefined,
              ),
          )
        : undefined;
    const key =
        params || sent
            ? `${path} ${JSON.stringify(params ?? {})} ${JSON.stringify(sent ?? {})}`
            : path;
    const cached = views.get(key);
    if (cached !== undefined) return (await cached) as ViewOf<P>;
    const reading = unwrap<unknown>(
        params
            ? webApi(c).GET(path as typeof KITCHEN_PRODUCT_VIEW, {
                  params: { path: params as { food_id: string } },
              })
            : sent
              ? webApi(c).GET(path as typeof TODAY_VIEW, {
                    params: { query: sent },
                })
              : webApi(c).GET(path as typeof SETTINGS_VIEW),
    );
    views.set(key, reading);
    c.set("apiViews", views);
    let view: ViewOf<P>;
    try {
        view = (await reading) as ViewOf<P>;
    } catch (err) {
        // A failed read is not kept: a later read in the request asks again.
        views.delete(key);
        throw err;
    }
    if (c.get("siteViewer") === undefined) {
        c.set("siteViewer", siteViewerFromMe(view.viewer));
    }
    return view;
}

/**
 * A view this request already has from another call (the inbox's call answers
 * the shell too): later reads of `path` use it instead of asking the api. One
 * already read or asked for stays.
 */
export function knownView<P extends ViewPath>(
    c: Context,
    path: P,
    view: ViewOf<P>,
): void {
    const views = c.get("apiViews") ?? new Map<string, Promise<unknown>>();
    if (!views.has(path)) views.set(path, Promise.resolve(view));
    c.set("apiViews", views);
}

/**
 * Read `path` before the route's guard, so the guard's viewer is the view's
 * and the page costs one api call. Signed out (401), the guard draws the
 * sign-in page as it would after `/me`; any other failure is the app's.
 */
export function viewFirst(
    path: ViewPath,
    /** The view's query, as the page's loader reads it (the inbox's shell). */
    query?: Record<string, string>,
) {
    return createMiddleware(async (c, next) => {
        try {
            await apiView(c, path, undefined, query);
        } catch (err) {
            if (!(err instanceof ApiCallError) || err.status !== 401) throw err;
            c.set("siteViewer", null);
        }
        await next();
    });
}
