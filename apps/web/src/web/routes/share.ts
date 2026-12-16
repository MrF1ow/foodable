import { Hono } from "hono";
import { readShare } from "../../view/lib/share.js";
import { requireSiteUser } from "../middleware.js";
import { renderRecipesListPage } from "../loaders.js";
import { shareImportPrefill } from "../share-import-prefill.js";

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
