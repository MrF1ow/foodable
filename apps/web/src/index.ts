import { Hono, type Context } from "hono";
import { cors } from "hono/cors";
import { bodyLimit } from "hono/body-limit";
import { compress } from "hono/compress";
import { maskIp, redactPathForAccessLog } from "./net.js";
import { clientIpConfigBootLine, getClientIpConfig } from "./client-ip.js";
import { assertParitySeamsAllowed } from "./view/lib/parity-seams.js";
import {
    appScriptHref,
    appStylesheetHref,
    appV2ScriptHref,
    appV2StylesheetHref,
    getAppCss,
    getAppJs,
    getAppV2Css,
    getAppV2Js,
    getScannerWasm,
    getScannerZxingJs,
    scannerWasmHref,
    scannerZxingScriptHref,
    warmWidgets,
} from "./widgets.js";
import { BRAND_SVGS } from "@foodable/tokens/brand";
import { APP_FONTS } from "@foodable/tokens";
import {
    apiBaseUrl,
    boundedFetch,
    relayApiCookies,
    unwrapEmpty,
    visitorIp,
    webApi,
} from "./web/api.js";
import { loginRoute } from "./web/login.js";
import { apiFailureResponse } from "./web/api-failure.js";
import { HANDED_OFF_ROUTES, handOffToApi } from "./web/api-handoff.js";
import { foodsRoutes } from "./web/routes/foods.js";
import { fridgeRoutes } from "./web/routes/fridge.js";
import { groceryRoutes } from "./web/routes/grocery.js";
import { nutritionRoutes } from "./web/routes/nutrition.js";
import { recipesRoutes } from "./web/routes/recipes.js";
import { sharedRecipeImportRoutes } from "./web/routes/recipes-shared-import.js";
import { shareRoutes } from "./web/routes/share.js";
import { shareLinksRoutes } from "./web/routes/share-links.js";
import { shareLinkManageRoutes } from "./web/routes/share-links-manage.js";
import { manifestJson } from "./web/manifest.js";
import { householdRoutes } from "./web/routes/household.js";
import { settingsRoutes } from "./web/routes/settings.js";
import { noticeActionRoutes } from "./web/routes/notices.js";
import { notificationsRoutes } from "./web/routes/notifications.js";
import { devGalleryRoutes } from "./web/routes/dev-gallery.js";
import { trendsRoutes } from "./web/routes/trends.js";
import { logRoutes } from "./web/routes/log.js";
import { flashToastMiddleware } from "./web/components/toast.js";
import { legacyRedirects } from "./web/legacy-redirects.js";

const app = new Hono();

/** Liveness and readiness: no access log line, no compression. */
const HEALTH_PATHS = new Set(["/health", "/healthz", "/readyz"]);

// Access log — records every non-health HTTP request (method, path, status,
// duration, masked client subnet). Registered first so it runs outermost and
// observes the final response status. /health, /healthz and /readyz are skipped to keep
// the platform's frequent health checks from evicting real traffic from the
// buffer.
// Paths that carry a secret (an export link, a share token) are redacted.
app.use("*", async (c, next) => {
    const pathRaw = new URL(c.req.url).pathname;
    if (HEALTH_PATHS.has(pathRaw)) return next();
    const start = performance.now();
    await next();
    if (c.get("suppressAccessLog")) return;
    const ms = Math.round(performance.now() - start);
    const ip = maskIp(visitorIp(c));
    const path = redactPathForAccessLog(pathRaw);
    console.log(
        `[req] ${c.req.method} ${path} ${c.res.status} ${ms}ms ip=${ip}`,
    );
});

// Response compression. The nutrition page is hundreds of kilobytes of HTML,
// and over Tailscale that transfer was most of a tab visit. gzip only,
// negotiated from Accept-Encoding; compress() adds Vary: Accept-Encoding.
// Order matters three ways: inside the access log, so it logs the final
// status; outside the security headers, so compress() copies them onto the
// encoded response; outside flashToastMiddleware, which reads the HTML body
// as text and would otherwise read gzip bytes.
//
// Fonts and images are already compressed, so the allowlist is narrower than
// Hono's default (which includes image/x-icon).
const COMPRESSIBLE_TYPES = new Set([
    "text/html",
    "text/css",
    "text/javascript",
    "application/javascript",
    "image/svg+xml",
    "application/json",
    "text/plain",
]);

function compressibleContentType(contentType: string): boolean {
    // Handlers send parameters (`text/css; charset=utf-8`). Compare the
    // media type only. The event-stream guard stays even though that type
    // is not in the set, so widening the set later cannot start buffering
    // an event stream.
    const media = contentType.split(";", 1)[0]?.trim().toLowerCase() ?? "";
    if (media === "text/event-stream") return false;
    return COMPRESSIBLE_TYPES.has(media);
}

const gzipResponses = compress({
    encoding: "gzip",
    contentTypeFilter: compressibleContentType,
});

app.use("*", async (c, next) => {
    const path = new URL(c.req.url).pathname;
    if (HEALTH_PATHS.has(path)) {
        return next();
    }
    return gzipResponses(c, next);
});

// Security headers
app.use("*", async (c, next) => {
    await next();
    c.header("X-Content-Type-Options", "nosniff");
    if (!c.res.headers.get("X-Frame-Options")) {
        c.header("X-Frame-Options", "DENY");
    }
    if (!c.res.headers.get("Content-Security-Policy")) {
        // img-src data: — form.css draws the <select> chevron as an inline
        // SVG data URI. script-src 'unsafe-inline' dates from srcdoc widget
        // frames, which inherited this policy; app pages no longer need it,
        // and dropping it is its own change.
        c.header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval'; connect-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; img-src 'self' data:; worker-src 'self'; manifest-src 'self'; frame-ancestors 'none'",
        );
    }
    c.header("Referrer-Policy", "no-referrer");
});

// Every Set-Cookie an api call answered with reaches the browser (Q43): inside
// compression and the security headers, so both copy it onto their response.
app.use("*", relayApiCookies);

// Body limit. The profile-picture upload is the one route left out: it has a
// stricter limit of its own that answers with the Settings page, which this
// JSON refusal would otherwise pre-empt for a photo over 1 MB.
const appBodyLimit = bodyLimit({
    maxSize: 1024 * 1024,
    onError: (c) => c.json({ error: "payload_too_large" }, 413),
});
app.use("*", (c, next) =>
    c.req.method === "POST" && c.req.path === "/settings/account/photo"
        ? next()
        : appBodyLimit(c, next),
);

// CORS
app.use(
    "*",
    cors({
        origin: (origin) => {
            if (!origin) return null;
            if (
                origin.match(/^https?:\/\/localhost(:\d+)?$/) ||
                origin.match(/^https?:\/\/127\.0\.0\.1(:\d+)?$/)
            ) {
                return origin;
            }
            const allowed =
                process.env.ALLOWED_ORIGINS?.split(",").map((o) => o.trim()) ??
                [];
            return allowed.includes(origin) ? origin : null;
        },
        allowMethods: ["GET", "POST", "DELETE", "OPTIONS"],
        // allowHeaders is deliberately omitted so Hono reflects the preflight's
        // Access-Control-Request-Headers verbatim (and appends
        // Vary: Access-Control-Request-Headers). A static list structurally
        // cannot work here: the 2026-07-28 revision defines an open-ended
        // Mcp-Param-* family (sent whenever a tool declares x-mcp-header), and
        // CORS allow-lists match exact names, not prefixes — so a pinned list
        // silently breaks any such tool for browser clients. Reflection adds no
        // exposure in this configuration: `origin` above is a strict allowlist,
        // so only origins we already trust get an Allow-Origin at all, and
        // credentials is false, so no cookies or Authorization are attached by
        // the browser on our behalf.
        exposeHeaders: [
            "Mcp-Session-Id",
            "Mcp-Protocol-Version",
            "Content-Type",
        ],
        credentials: false,
        maxAge: 86400,
    }),
);

// Shutdown gate. The signal handlers at the bottom of this file flip
// `shuttingDown`, and from that instant every request is refused here with
// 503 + Retry-After, before any route: during a deploy (SIGTERM) a page load
// is told to come back rather than failing. Registered after CORS so the
// refusal still carries Allow-Origin and is still access logged.
// Per instance by design: graceful-shutdown gate for this process only.
let shuttingDown = false;

// Exported for src/index.test.ts, which flips the flag directly rather than
// calling shutdown(), which would exit the test runner.
export function setShuttingDownForTest(value: boolean): void {
    shuttingDown = value;
}

app.use("*", async (c, next) => {
    if (!shuttingDown) return next();
    // /health is gated too, on purpose: a health check that starts failing is
    // how the platform's load balancer learns to stop routing here.
    return c.json({ error: "shutting_down" }, 503, { "Retry-After": "1" });
});

// Public share pages (/s/:token). Before the flash-toast and legacy-redirect
// middleware below, so neither touches them, and with no session lookup: the
// token is the whole credential.
app.route("/", shareLinksRoutes);

// OAuth and sign-in (/register, /authorize, /approve, /token) and the export
// downloads (/exports/<token>) are the api's; one that reaches the web is
// handed to it (web/api-handoff.ts), so the web never signs anyone in or reads
// an archive itself. Only on the methods 767f9128 and d3bb0311 answered: any
// other falls through to the plain 404.
for (const [method, path] of HANDED_OFF_ROUTES) {
    if (method === "GET") app.get(path, handOffToApi);
    else app.post(path, handOffToApi);
}

// The sign-in page for a login session the api holds (Q42): /authorize and a
// refused /approve send the browser here.
app.get("/login", loginRoute);

app.use("*", flashToastMiddleware);

app.use("*", legacyRedirects());

app.route("/", nutritionRoutes);
app.route("/", foodsRoutes);
app.route("/", fridgeRoutes);
app.route("/", groceryRoutes);
app.route("/", sharedRecipeImportRoutes);
app.route("/", recipesRoutes);
app.route("/", shareLinkManageRoutes);
app.route("/", shareRoutes);
app.route("/", householdRoutes);
app.route("/", settingsRoutes);
app.route("/", noticeActionRoutes);
app.route("/", notificationsRoutes);
app.route("/", devGalleryRoutes);
app.route("/", logRoutes);
app.route("/", trendsRoutes);

// Sign out: the api revokes the session and clears its cookie (and a leftover
// nm_site); relayApiCookies carries both onto this redirect (Q43).
app.get("/logout", async (c) => {
    await unwrapEmpty(webApi(c).POST("/auth/logout"));
    return c.redirect("/");
});

// Static assets. Login and the household app share /app.css (assembled from
// the widget partials by src/web/assets.ts) and /app.js (the client bundle from
// src/web/client/). Marketing HTML, its stylesheet and site.js are gone;
// leftover files on disk must not become routes (a registered path that
// reads a missing file 500s). App fonts are served from the APP_FONTS
// allowlist below.
app.get("/robots.txt", async (c) => {
    return c.body(await Bun.file("./public/robots.txt").text(), 200, {
        "Content-Type": "text/plain",
    });
});
function appAssetCacheControl(
    c: { req: { query: (k: string) => string | undefined } },
    currentHref: string,
): string {
    const v = c.req.query("v");
    const currentV = new URL(`http://x${currentHref}`).searchParams.get("v");
    if (v && currentV && v === currentV) {
        return "public, max-age=31536000, immutable";
    }
    return "no-cache";
}

app.get("/app.css", async (c) => {
    const href = appStylesheetHref();
    return c.body(await getAppCss(), 200, {
        "Content-Type": "text/css; charset=utf-8",
        "Cache-Control": appAssetCacheControl(c, href),
    });
});
app.get("/app.js", async (c) => {
    const href = appScriptHref();
    return c.body(await getAppJs(), 200, {
        "Content-Type": "text/javascript; charset=utf-8",
        "Cache-Control": appAssetCacheControl(c, href),
    });
});
// The household shell's stylesheet and script, served like the pair above.
app.get("/app-v2.css", async (c) => {
    const href = appV2StylesheetHref();
    return c.body(await getAppV2Css(), 200, {
        "Content-Type": "text/css; charset=utf-8",
        "Cache-Control": appAssetCacheControl(c, href),
    });
});
app.get("/app-v2.js", async (c) => {
    const href = appV2ScriptHref();
    return c.body(await getAppV2Js(), 200, {
        "Content-Type": "text/javascript; charset=utf-8",
        "Cache-Control": appAssetCacheControl(c, href),
    });
});
app.get("/app-v2-scanner.js", async (c) => {
    try {
        const href = scannerZxingScriptHref();
        return c.body(await getScannerZxingJs(), 200, {
            "Content-Type": "text/javascript; charset=utf-8",
            "Cache-Control": appAssetCacheControl(c, href),
        });
    } catch {
        return c.text("Scanner unavailable", 503);
    }
});
app.get("/app-v2-scanner.wasm", async (c) => {
    try {
        const href = scannerWasmHref();
        return c.body(await getScannerWasm(), 200, {
            "Content-Type": "application/wasm",
            "Cache-Control": appAssetCacheControl(c, href),
        });
    } catch {
        return c.text("Scanner unavailable", 503);
    }
});
app.get("/favicon.ico", async (c) => {
    try {
        const file = Bun.file("./public/favicon.ico");
        return c.body(await file.arrayBuffer(), 200, {
            "Content-Type": "image/x-icon",
        });
    } catch {
        return c.notFound();
    }
});
app.get("/apple-touch-icon.png", async (c) => {
    const file = Bun.file("./public/apple-touch-icon.png");
    if (!(await file.exists())) return c.notFound();
    return c.body(await file.arrayBuffer(), 200, {
        "Content-Type": "image/png",
    });
});
for (const icon of ["icon-192.png", "icon-512.png", "icon-maskable-512.png"]) {
    app.get(`/${icon}`, async (c) => {
        const file = Bun.file(`./public/${icon}`);
        if (!(await file.exists())) return c.notFound();
        return c.body(await file.arrayBuffer(), 200, {
            "Content-Type": "image/png",
        });
    });
}
app.get("/manifest.webmanifest", async (c) => {
    const href = "/manifest.webmanifest";
    return c.body(manifestJson(), 200, {
        "Content-Type": "application/manifest+json; charset=utf-8",
        "Cache-Control": appAssetCacheControl(c, href),
    });
});
app.get("/sw.js", async (c) => {
    const file = Bun.file("./src/web/client/sw.js");
    return c.body(await file.text(), 200, {
        "Content-Type": "text/javascript; charset=utf-8",
        "Service-Worker-Allowed": "/",
        "Cache-Control": "no-cache",
    });
});
// Rendered from src/brand.ts, the source the committed public/brand/ files
// are generated from, so the served SVG cannot lag behind an edit.
app.get("/brand/:file", (c) => {
    const render = Object.hasOwn(BRAND_SVGS, c.req.param("file"))
        ? BRAND_SVGS[c.req.param("file")]
        : undefined;
    if (!render) return c.notFound();
    return c.body(render(), 200, {
        "Content-Type": "image/svg+xml; charset=utf-8",
    });
});

// Self-hosted web fonts for the app and login (OFL 1.1), listed once in
// src/tokens.ts. An allowlist, so a stray file in public/fonts never becomes
// a route.
const FONTS = new Set<string>(APP_FONTS.map((f) => f.file));
app.get("/fonts/:file", async (c) => {
    const name = c.req.param("file");
    if (!FONTS.has(name)) return c.notFound();
    const file = Bun.file(`./public/fonts/${name}`);
    if (!(await file.exists())) return c.notFound();
    return c.body(await file.arrayBuffer(), 200, {
        "Content-Type": "font/woff2",
        "Cache-Control": "public, max-age=31536000, immutable",
    });
});

// Liveness: the web process serves (I17). /health is the older name, kept for
// the deploy checks that still ask it.
const live = (c: Context) => c.text("ok");
app.get("/healthz", live);
app.get("/health", live);

// Readiness: the web can serve pages only while the api answers its own
// /readyz (both pools up, every migration applied). The platform's deploy
// check, and caddy's through it, wait on this, so a wrong API_URL or an api
// that cannot start never goes live serving 502s. Only the verdict is sent:
// the api's detail stays on the private network.
app.get("/readyz", async (c) => {
    try {
        const res = await boundedFetch(`${apiBaseUrl()}/readyz`);
        await res.arrayBuffer();
        if (res.ok) return c.text("ok");
    } catch {
        // Unreachable or too slow: not ready either.
    }
    return c.text("api not ready", 503);
});

// Error handler. An api failure no route answered is a page (web/api-failure.ts):
// the sign-in page, a gate or the error page, never a JSON body.
app.onError(async (err, c) => {
    const page = await apiFailureResponse(c, err);
    if (page) return page;
    console.error("Unhandled error:", err);
    return c.json({ error: "internal_server_error" }, 500);
});

const port = parseInt(process.env.PORT || "8080");

// Boot side effects run only when this file IS the entrypoint. src/index.test.ts
// imports `app` to pin the shutdown gate's position in the middleware chain, and
// an import must not register signal handlers.
// `bun run src/index.ts` still takes this branch — verified: import.meta.main is
// true for the entrypoint and false under `bun test`.
if (import.meta.main) {
    try {
        // First, so a parity variable in the deploy is named before anything
        // else is checked (view/lib/parity-seams.ts).
        assertParitySeamsAllowed();
        console.log(clientIpConfigBootLine(getClientIpConfig()));
    } catch (err) {
        console.error(err instanceof Error ? err.message : String(err));
        process.exit(1);
    }

    console.log(`Foodable server listening on [::]:${port}`);

    // Assemble the app's stylesheets and bundles (and the widgets the dev
    // gallery shows) up front, so a broken partial fails fast at boot.
    await warmWidgets();

    // The web runs no background jobs and holds no database connection: the
    // api runs every sweep (Q15).

    process.on("SIGTERM", () => shutdown("SIGTERM"));
    process.on("SIGINT", () => shutdown("SIGINT"));
}

// Exit cleanly on shutdown signals (e.g. deploys). Setting `shuttingDown` arms
// the 503 gate above; the web holds no sessions or connections to drain.
function shutdown(signal: string): void {
    if (shuttingDown) return;
    shuttingDown = true;
    console.log(`Received ${signal}, shutting down...`);
    setTimeout(() => process.exit(0), 250);
}
// Exported for src/index.test.ts, which drives the real route table through
// app.request(). Bun serves from the default export below.
export { app };

export default {
    port,
    // Dual-stack: IPv6 and IPv4 clients both connect (a platform's private
    // network may be IPv6 only), as the api binds :: too.
    hostname: "::",
    // A page that waits on several api reads can pass Bun's 10s default.
    idleTimeout: 120,
    fetch: app.fetch,
};
