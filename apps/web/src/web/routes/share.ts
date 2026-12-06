import { Hono } from "hono";
import { readShare } from "../../view/lib/share.js";
import { requireSiteUser } from "../middleware.js";
import { renderRecipesListPage } from "../loaders.js";
import { shareImportPrefill } from "../share-import-prefill.js";
import { shareArrivedDisclosure } from "../components/share-arrived.js";
import { renderBarePage, type ThemePref } from "../shell.js";
import { apiProfile } from "../settings-api.js";

export const shareRoutes = new Hono();

function shareQuery(c: { req: { query: (k: string) => string | undefined } }) {
    return readShare({
        title: c.req.query("title"),
        text: c.req.query("text"),
        url: c.req.query("url"),
    });
}

shareRoutes.get("/share", requireSiteUser, async (c) => {
    const share = shareQuery(c);
    const prefill = shareImportPrefill(share);
    const page = await renderRecipesListPage(c, prefill);
    return c.html(page.html, page.status);
});

shareRoutes.get("/share/probe", requireSiteUser, async (c) => {
    const share = shareQuery(c);
    const profile = await apiProfile(c);
    const theme: ThemePref =
        profile?.theme === "light" || profile?.theme === "dark"
            ? profile.theme
            : "system";
    const body = `<h1>Share probe</h1>
<p class="muted">Read-only view of what the share target received.</p>
<section class="panel">
${shareArrivedDisclosure(share, { open: true })}
</section>`;
    return c.html(renderBarePage("Share probe", body, theme));
});
