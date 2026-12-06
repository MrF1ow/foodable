import { Hono } from "hono";
import { ApiCallError } from "../api.js";
import { startShell, viewerChromeWithAttention } from "../attention.js";
import { forbiddenDashboardHtml, notAllowedHtml } from "../gates.js";
import { rowId } from "../kitchen-api.js";
import { memberOf, requireSiteUser, resolveSiteViewer } from "../middleware.js";
import { renderTrendsV2Page, trendsPageDataOf } from "../pages/v2/trends.js";
import { apiView, TRENDS_VIEW } from "../views-api.js";

export const trendsRoutes = new Hono();

trendsRoutes.get("/trends", requireSiteUser, async (c) => {
    const member = c.req.query("member");
    const month = c.req.query("month");
    const range = c.req.query("range");
    const asked = member?.trim();
    const userId = c.get("userId");
    let view;
    startShell(c);
    try {
        view = await apiView(c, TRENDS_VIEW, undefined, {
            // A member id that is not a uuid names no member: refused as one
            // outside the household.
            member: asked && asked !== userId ? rowId(asked) : undefined,
        });
    } catch (err) {
        if (err instanceof ApiCallError && err.status === 403) {
            return c.html(notAllowedHtml(), 403);
        }
        throw err;
    }
    const viewer = await resolveSiteViewer(c);
    const viewerMember = viewer ? memberOf(viewer) : null;
    const rows = view.page;
    if (!viewerMember || !rows) return c.html(forbiddenDashboardHtml(), 403);
    const chrome = await viewerChromeWithAttention(
        c,
        rows.viewer_profile,
        viewerMember,
    );
    const data = trendsPageDataOf(
        rows,
        { ...chrome, subjectLabel: rows.subject_name ?? undefined },
        { month, range, member },
    );
    return c.html(renderTrendsV2Page(data));
});
