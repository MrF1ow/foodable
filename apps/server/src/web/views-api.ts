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

declare module "hono" {
    interface ContextVariableMap {
        apiViews?: Map<string, unknown>;
    }
}

/** The page's view for this request: read once, and its viewer becomes the request's. */
export async function apiView<P extends ViewPath>(
    c: Context,
    path: P,
    /** The path's `{param}`s, for a view of one thing (a food's product page). */
    params?: Record<string, string>,
): Promise<ViewOf<P>> {
    const views = c.get("apiViews") ?? new Map<string, unknown>();
    const key = params ? `${path} ${JSON.stringify(params)}` : path;
    const cached = views.get(key);
    if (cached !== undefined) return cached as ViewOf<P>;
    const view = (await unwrap(
        params
            ? webApi(c).GET(path as typeof KITCHEN_PRODUCT_VIEW, {
                  params: { path: params as { food_id: string } },
              })
            : webApi(c).GET(path as typeof SETTINGS_VIEW),
    )) as ViewOf<P>;
    views.set(key, view);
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
