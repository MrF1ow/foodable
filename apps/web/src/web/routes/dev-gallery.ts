import { Hono } from "hono";
import { createMiddleware } from "hono/factory";
import { isLocalDev } from "../../view/lib/flags.js";
import { forbiddenDashboardHtml } from "../gates.js";
import { viewBase } from "../settings-api.js";
import { SETTINGS_VIEW } from "../views-api.js";
import { requireSiteUser } from "../middleware.js";
import { renderDevGalleryV2Page } from "../pages/dev-gallery.js";

export const devGalleryRoutes = new Hono();

const localDevOnly = createMiddleware(async (c, next) => {
    if (!isLocalDev()) {
        return c.text("Not found", 404);
    }
    return next();
});

devGalleryRoutes.get(
    "/dev/gallery-v2",
    requireSiteUser,
    localDevOnly,
    async (c) => {
        const base = await viewBase(c, SETTINGS_VIEW);
        if ("html" in base) return c.html(forbiddenDashboardHtml(), 403);
        return c.html(renderDevGalleryV2Page(base.chrome));
    },
);
