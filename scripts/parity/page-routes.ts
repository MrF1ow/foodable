// The household web app's GET routes, for `bun run parity:pages`.
//
// PAGE_ROUTES lists every GET route that answers with a page, with the seed
// values its parameters take; NOT_PAGES lists the rest with a reason. The
// composed app's routes are enumerated and every GET route must be in exactly
// one of the two (apps/web/tests/parity/pages.test.ts), so a new page route
// cannot ship without a golden.
//
// A parameter value is a seed id `["recipe", 1]` or a plain string. A query
// string may name a seed id the same way: `{client:1}` is the first client's id,
// and `{day:2}` is the date two days after the frozen day (`{day:-1}`: before).

export type ParamValue = [kind: string, n: number] | string;

/**
 * The paths in a Hono route table that can answer a GET: routes declared with
 * get(), with on(["GET", …]) or with all(), which Hono lists as ALL (as it
 * does a use() middleware, so those are listed too, as "not a page" with a
 * reason). A page registered with all() or on() cannot skip its golden.
 */
export function scanGetRoutes(
    routes: readonly { method: string; path: string }[],
): string[] {
    const seen = new Set<string>();
    for (const r of routes) {
        if (r.method === "GET" || r.method === "ALL") seen.add(r.path);
    }
    return [...seen].sort();
}

/**
 * Who asks: four signed-in people, and nobody (no cookie). The admin is the
 * seed's second person: she holds the managers' rights and none of the
 * owner's, and has no goals (so she is also the first-run state of Today and
 * of Trends).
 */
export const PAGE_VIEWERS = [
    { id: "owner", user: 1 },
    { id: "admin", user: 2 },
    { id: "member", user: 3 },
    { id: "nohome", user: 4 },
    { id: "anon", user: null },
] as const;
export type PageViewer = (typeof PAGE_VIEWERS)[number]["id"];
/** The viewers a page is recorded for unless its route says otherwise. */
export const SIGNED_IN: readonly PageViewer[] = [
    "owner",
    "admin",
    "member",
    "nohome",
];

export type PageRoute = {
    /** The route as the app declares it, e.g. "/recipes/:id". */
    pattern: string;
    /** One entry per page to record; omitted for a route without parameters. */
    params?: Record<string, ParamValue>[];
    /** A query string, with its "?", added to every request of this route. */
    query?: string;
    /**
     * A name for a route recorded more than once with different queries; the
     * golden is `<path>/<name>.<viewer>.html`.
     */
    name?: string;
    /** Who is recorded asking; the three signed-in viewers when omitted. */
    viewers?: readonly PageViewer[];
    /**
     * Response headers to record besides the standard set (status,
     * content-type, location, cache-control and the static security headers).
     */
    headers?: readonly string[];
    /**
     * Record the body as its sha256 and length instead of its text: for a
     * route that answers an image.
     */
    bodyHash?: boolean;
    /**
     * The delete switch the request runs under (see CallSpec.switches in
     * calls.ts): the household's "Any agent can delete" turned Off for this
     * request only. The recorder sets it before the request and puts the
     * seed's value back after, outside the rows the request changed.
     */
    switches?: { household: "off" };
};

/** The response headers every golden's first line records, after the status. */
export const RECORDED_HEADERS = [
    "content-type",
    "location",
    "cache-control",
    "content-security-policy",
    "x-frame-options",
    "x-content-type-options",
    "referrer-policy",
    "vary",
] as const;

// A valid PKCE challenge (RFC 7636's example) and a redirect the app allows.
const AUTHORIZE =
    "response_type=code&client_id={client:1}" +
    "&redirect_uri=https%3A%2F%2Fclaude.ai%2Fapi%2Fmcp%2Fauth_callback" +
    "&state=parity-state" +
    "&code_challenge=E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM" +
    "&code_challenge_method=S256";
const without = (drop: string) =>
    "?" +
    AUTHORIZE.split("&")
        .filter((kv) => !kv.startsWith(`${drop}=`))
        .join("&");
const swap = (key: string, value: string) =>
    "?" +
    AUTHORIZE.split("&")
        .map((kv) => (kv.startsWith(`${key}=`) ? `${key}=${value}` : kv))
        .join("&");

// The OAuth consent page. An agent's browser opens it signed out; it is one
// sign-in page whether or not the visitor has a site cookie (there is no
// separate consent step), recorded for both. Each way it can refuse is JSON
// with a 400, recorded so the replacement answers alike.
const AUTHORIZE_PAGES: PageRoute[] = [
    {
        pattern: "/authorize",
        name: "valid",
        query: `?${AUTHORIZE}`,
        viewers: ["anon", "owner"],
    },
    {
        pattern: "/authorize",
        name: "unknown-client",
        query: swap("client_id", "00000000-0000-4000-8000-ffffffffffff"),
        viewers: ["anon"],
    },
    {
        pattern: "/authorize",
        name: "bad-redirect",
        query: swap("redirect_uri", "https%3A%2F%2Fevil.example%2Fcallback"),
        viewers: ["anon"],
    },
    {
        pattern: "/authorize",
        name: "no-challenge",
        query: without("code_challenge"),
        viewers: ["anon"],
    },
    {
        pattern: "/authorize",
        name: "wrong-method",
        query: swap("code_challenge_method", "plain"),
        viewers: ["anon"],
    },
    {
        pattern: "/authorize",
        name: "wrong-type",
        query: swap("response_type", "token"),
        viewers: ["anon"],
    },
    {
        pattern: "/authorize",
        name: "missing-state",
        query: without("state"),
        viewers: ["anon"],
    },
];

// The GET routes that answer something other than a page: the JSON the log
// sheet fetches, a share target's probe, a picture, and two redirects. They are
// recorded the same way (status, headers, body) for the household's owner and a
// member, with the inputs a person gives them: a search word, a barcode, a
// meal's id.
const WEB_DATA = ["owner", "member"] as const;
const RATE_LIMIT = ["x-ratelimit-limit", "x-ratelimit-remaining"];
const SEARCHES: [name: string, query: string][] = [
    ["milk", "?q=milk"],
    ["egg-limit-one", "?q=egg&limit=1"],
    ["barcode", "?q=0096619000013"],
    ["kirkland", "?q=kirkland"],
    ["history", "?q=chicken"],
    ["no-match", "?q=zzzzqx"],
    ["empty", "?q="],
];
const FOOD_SEARCHES: [name: string, query: string][] = [
    ["milk", "?q=milk"],
    ["barcode", "?q=0096619000013"],
    ["kirkland", "?q=kirkland"],
    ["empty", "?q="],
];
const WEB_DATA_ROUTES: PageRoute[] = [
    ...SEARCHES.map(([name, query]) => ({
        pattern: "/api/log/search",
        name,
        query,
        viewers: WEB_DATA,
        headers: RATE_LIMIT,
    })),
    {
        pattern: "/api/log/meal/:id",
        params: [
            { id: ["meal", 1] },
            { id: ["meal", 8] },
            { id: ["meal", 99999] },
            { id: "not-a-uuid" },
        ],
        viewers: WEB_DATA,
    },
    ...FOOD_SEARCHES.map(([name, query]) => ({
        pattern: "/api/foods/search",
        name,
        query,
        viewers: WEB_DATA,
    })),
    {
        // Adam Admin has a picture; Alice Owner and a made-up id have none.
        pattern: "/avatars/:userId",
        params: [
            { userId: ["user", 2] },
            { userId: ["user", 1] },
            { userId: ["user", 99999] },
            { userId: "not-a-uuid" },
        ],
        viewers: WEB_DATA,
        headers: ["content-disposition", "etag"],
        bodyHash: true,
    },
    { pattern: "/share/probe", viewers: WEB_DATA },
    {
        pattern: "/share/probe",
        name: "shared",
        query: "?title=Pasta&text=Cook%20it%20well&url=https%3A%2F%2Fexample.com%2Fpasta",
        viewers: WEB_DATA,
    },
    // The redirect and the cookie it clears; the session itself is not touched.
    { pattern: "/logout", viewers: WEB_DATA, headers: ["set-cookie"] },
    { pattern: "/nutrition/layout", viewers: WEB_DATA },
];

// The queries that change what a page shows, each recorded under a name beside
// the page's default (`recipes/recipe-1/cook.owner.html` next to
// `recipes/recipe-1.owner.html`). Whoever a query changes the answer for is
// recorded: the owner always, a member where her view differs (a version, a
// sheet with controls, someone else's data), and a person with no household
// where the query names another person, which she must not see.
// The admin is recorded wherever a role can change the page: she holds the
// managers' rights and not the owner's, so she is asked for what the member and
// the owner differ on.
const OWNER_ONLY: readonly PageViewer[] = ["owner"];
const OWNER_ADMIN: readonly PageViewer[] = ["owner", "admin"];
const OWNER_MEMBER: readonly PageViewer[] = ["owner", "admin", "member"];
const OWNER_MEMBER_NOHOME: readonly PageViewer[] = SIGNED_IN;
const MIA = "{user:3}";
const ALICE = "{user:1}";
const GHOST = "{user:99999}";

const QUERY_PAGES: PageRoute[] = [
    // Today: whose day, and which day.
    {
        pattern: "/",
        name: "member-mia",
        query: `?member=${MIA}`,
        viewers: OWNER_MEMBER_NOHOME,
    },
    {
        pattern: "/",
        name: "member-alice",
        query: `?member=${ALICE}`,
        viewers: ["admin", "member"],
    },
    {
        pattern: "/",
        name: "member-unknown",
        query: `?member=${GHOST}`,
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/",
        name: "date-yesterday",
        query: "?date={day:-1}",
        viewers: OWNER_ONLY,
    },
    // Trends: whose, and over how long. `month` is read and ignored.
    {
        pattern: "/trends",
        name: "member-mia",
        query: `?member=${MIA}`,
        viewers: OWNER_MEMBER_NOHOME,
    },
    {
        pattern: "/trends",
        name: "member-alice",
        query: `?member=${ALICE}`,
        viewers: ["admin", "member"],
    },
    {
        pattern: "/trends",
        name: "member-unknown",
        query: `?member=${GHOST}`,
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/trends",
        name: "range-7",
        query: "?range=7",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/trends",
        name: "range-90",
        query: "?range=90",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/trends",
        name: "range-365",
        query: "?range=365",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/trends",
        name: "month",
        query: "?month=2026-10",
        viewers: OWNER_ONLY,
    },
    // The inbox's two filters.
    {
        pattern: "/notifications",
        name: "bucket-personal",
        query: "?bucket=personal",
        viewers: OWNER_MEMBER,
    },
    {
        pattern: "/notifications",
        name: "bucket-household",
        query: "?bucket=household",
        viewers: OWNER_MEMBER,
    },
    // Recipes: search, filters and the day to plan for.
    {
        pattern: "/recipes",
        name: "q-pasta",
        query: "?q=pasta",
        viewers: OWNER_MEMBER,
    },
    {
        pattern: "/recipes",
        name: "q-no-match",
        query: "?q=zzzzqx",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/recipes",
        name: "filter-cookable",
        query: "?filter=cookable",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/recipes",
        name: "filter-quick-favourites",
        query: "?filter=quick,favourites",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/recipes",
        name: "plan-date",
        query: "?plan_date={day:2}",
        viewers: OWNER_ONLY,
    },
    // One recipe: whose version, the cook, ingredient, add and plan sheets.
    // Recipe 1 has a variant for Mia; recipe 3 has none.
    {
        pattern: "/recipes/:id",
        params: [{ id: ["recipe", 1] }, { id: ["recipe", 3] }],
        name: "member-mia",
        query: `?member=${MIA}`,
        viewers: OWNER_MEMBER_NOHOME,
    },
    {
        pattern: "/recipes/:id",
        params: [{ id: ["recipe", 1] }],
        name: "member-alice",
        query: `?member=${ALICE}`,
        viewers: ["admin", "member"],
    },
    {
        pattern: "/recipes/:id",
        params: [{ id: ["recipe", 1] }],
        name: "member-unknown",
        query: `?member=${GHOST}`,
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/recipes/:id",
        params: [{ id: ["recipe", 1] }],
        name: "cook",
        query: "?cook=1",
        viewers: OWNER_MEMBER,
    },
    {
        pattern: "/recipes/:id",
        params: [{ id: ["recipe", 1] }],
        name: "cook-for-mia",
        query: `?cook=1&member=${MIA}`,
        viewers: OWNER_ADMIN,
    },
    {
        pattern: "/recipes/:id",
        params: [{ id: ["recipe", 1] }],
        name: "ingredient",
        query: "?ingredient={ingredient:1}",
        viewers: OWNER_MEMBER,
    },
    {
        pattern: "/recipes/:id",
        params: [{ id: ["recipe", 1] }],
        name: "add",
        query: "?add=1",
        viewers: OWNER_MEMBER,
    },
    {
        pattern: "/recipes/:id",
        params: [{ id: ["recipe", 1] }],
        name: "plan",
        query: "?plan=1&date={day:2}",
        viewers: OWNER_MEMBER,
    },
    {
        pattern: "/recipes/:id",
        params: [{ id: ["recipe", 4] }],
        name: "imported",
        query: "?imported=1",
        viewers: OWNER_ONLY,
    },
    // The cook sheet's preview, for a number of servings.
    {
        pattern: "/recipes/:id/cook/preview",
        params: [{ id: ["recipe", 1] }],
        name: "servings-2",
        query: "?servings=2",
        viewers: OWNER_MEMBER,
    },
    {
        pattern: "/recipes/:id/cook/preview",
        params: [{ id: ["recipe", 1] }],
        name: "servings-0",
        query: "?servings=0",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/recipes/:id/cook/preview",
        params: [{ id: ["recipe", 1] }],
        name: "servings-1000",
        query: "?servings=1000",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/recipes/:id/cook/preview/:version",
        params: [{ id: ["recipe", 1], version: ["user", 3] }],
        name: "servings-4",
        query: "?servings=4",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/recipes/:id/compare",
        params: [{ id: ["recipe", 1] }],
        name: "make-for-mia",
        query: `?make=${MIA}`,
        viewers: OWNER_ADMIN,
    },
    // The kitchen: a sheet opened by the address, and the store a list shows.
    {
        pattern: "/kitchen/fridge",
        name: "item",
        query: "?item={fridge:1}",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/kitchen/fridge",
        name: "add",
        query: "?add=1",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/kitchen/groceries",
        name: "line",
        query: "?line={line:1}",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/kitchen/groceries",
        name: "put-away",
        query: "?put-away=1",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/kitchen/groceries",
        name: "store",
        query: "?store={store:1}",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/kitchen/groceries",
        name: "two-stores",
        query: "?store={store:1}&store={store:2}",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/kitchen/usuals",
        name: "store",
        query: "?store={store:1}",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/kitchen/usuals",
        name: "q-milk",
        query: "?q=milk",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/kitchen/usuals",
        name: "food",
        query: "?food={food:2}",
        viewers: OWNER_ONLY,
    },
    {
        pattern: "/kitchen/usuals/add/barcode/:code",
        params: [{ code: "0096619000013" }],
        name: "store",
        query: "?store={store:1}",
        viewers: OWNER_ONLY,
    },
    // The owner's household-wide "Any agent can delete" turned Off: the page
    // every role opens says so, and tells a member whose switch is held Off.
    {
        pattern: "/settings/ai-connections",
        name: "household-off",
        viewers: SIGNED_IN,
        switches: { household: "off" },
    },
    // The saved foods' search; the old items address redirects with it.
    {
        pattern: "/settings/saved",
        name: "q-milk",
        query: "?q=milk",
        viewers: OWNER_MEMBER,
    },
    {
        pattern: "/settings/household/items",
        name: "q-milk",
        query: "?q=milk",
        viewers: OWNER_ONLY,
    },
];

export const PAGE_ROUTES: PageRoute[] = [
    // Signed out, every app path answers the sign-in page. "/" is kept in full;
    // every other route is asked for with no cookie too, and
    // tests/parity/signed-out.json says what it answered.
    { pattern: "/", viewers: [...SIGNED_IN, "anon"] },
    // The web's sign-in page: the api keeps the pending sign-in.
    { pattern: "/login", viewers: [...SIGNED_IN, "anon"] },
    { pattern: "/nutrition" },
    { pattern: "/trends" },
    { pattern: "/notifications" },
    { pattern: "/share" },
    { pattern: "/recipes" },
    {
        pattern: "/recipes/:id",
        params: [
            { id: ["recipe", 1] },
            { id: ["recipe", 3] },
            { id: ["recipe", 4] },
        ],
    },
    { pattern: "/recipes/:id/compare", params: [{ id: ["recipe", 1] }] },
    { pattern: "/recipes/:id/versions", params: [{ id: ["recipe", 1] }] },
    { pattern: "/recipes/:id/cook/preview", params: [{ id: ["recipe", 1] }] },
    {
        pattern: "/recipes/:id/cook/preview/:version",
        params: [{ id: ["recipe", 1], version: ["user", 3] }],
    },
    { pattern: "/kitchen/fridge" },
    { pattern: "/kitchen/groceries" },
    { pattern: "/kitchen/usuals" },
    { pattern: "/kitchen/usuals/:foodId", params: [{ foodId: ["food", 1] }] },
    {
        pattern: "/kitchen/usuals/add/barcode/:code",
        params: [{ code: "0096619000013" }],
    },
    {
        pattern: "/foods/:id",
        params: [
            { id: ["food", 1] },
            { id: ["food", 15] },
            { id: ["food", 13] },
        ],
    },
    {
        pattern: "/foods/by-barcode/:code",
        params: [{ code: "0096619000013" }, { code: "0000000000000" }],
    },
    { pattern: "/settings" },
    { pattern: "/settings/account" },
    { pattern: "/settings/account/timezone" },
    { pattern: "/settings/ai-connections" },
    { pattern: "/settings/display" },
    { pattern: "/settings/export" },
    { pattern: "/settings/flags" },
    { pattern: "/settings/goals" },
    { pattern: "/settings/help" },
    { pattern: "/settings/household" },
    { pattern: "/settings/household-settings" },
    { pattern: "/settings/household/invites" },
    { pattern: "/settings/household/items" },
    {
        pattern: "/settings/household/members/:userId",
        params: [{ userId: ["user", 1] }, { userId: ["user", 3] }],
    },
    { pattern: "/settings/household/places" },
    { pattern: "/settings/household/possible-duplicates" },
    { pattern: "/settings/household/readers" },
    { pattern: "/settings/household/restock" },
    { pattern: "/settings/household/rotate-token" },
    { pattern: "/settings/household/shared-links" },
    { pattern: "/settings/household/stores" },
    {
        pattern: "/settings/household/stores/:id",
        params: [{ id: ["store", 1] }],
    },
    { pattern: "/settings/household/timezone" },
    { pattern: "/settings/notifications" },
    { pattern: "/settings/nutrients" },
    { pattern: "/settings/product-score" },
    { pattern: "/settings/product-score/household" },
    { pattern: "/settings/saved" },
    { pattern: "/settings/saved/duplicates" },
    {
        pattern: "/settings/saved/duplicates/:a/:b",
        params: [{ a: ["food", 1], b: ["food", 15] }],
    },
    { pattern: "/settings/units" },
    {
        // The public page a share link opens; the token is the link's own.
        pattern: "/s/:file",
        viewers: [...SIGNED_IN, "anon"],
        params: [
            { file: "parityRecipeShareToken000000000000000000000" },
            { file: "parityListShareToken00000000000000000000000" },
            { file: "parityRecipeShareToken000000000000000000000.json" },
            { file: "not-a-token" },
        ],
    },
    ...QUERY_PAGES,
    ...AUTHORIZE_PAGES,
    ...WEB_DATA_ROUTES,
];

export const NOT_PAGES: { pattern: string; why: string }[] = [
    // Routes Hono lists for every method: middleware (use) and handlers (all).
    { pattern: "/*", why: "middleware for every request" },
    { pattern: "/s", why: "share-link rate limit (middleware)" },
    { pattern: "/s/*", why: "share-link rate limit (middleware)" },
    // Files the app serves; their bytes are hashed in pages/assets.json.
    { pattern: "/app-v2-scanner.js", why: "asset" },
    { pattern: "/app-v2-scanner.wasm", why: "asset" },
    { pattern: "/app-v2.css", why: "asset" },
    { pattern: "/app-v2.js", why: "asset" },
    { pattern: "/app.css", why: "asset" },
    { pattern: "/app.js", why: "asset" },
    { pattern: "/apple-touch-icon.png", why: "asset" },
    { pattern: "/icon-192.png", why: "asset" },
    { pattern: "/icon-512.png", why: "asset" },
    { pattern: "/icon-maskable-512.png", why: "asset" },
    { pattern: "/favicon.ico", why: "asset" },
    { pattern: "/brand/:file", why: "asset" },
    { pattern: "/fonts/:file", why: "asset" },
    { pattern: "/manifest.webmanifest", why: "asset" },
    { pattern: "/robots.txt", why: "asset" },
    { pattern: "/sw.js", why: "asset" },
    // Not HTML for a person.
    { pattern: "/health", why: "health check" },
    { pattern: "/healthz", why: "liveness check, as /health" },
    { pattern: "/readyz", why: "readiness check: 200 once the api answers" },
    {
        pattern: "/exports/:token",
        why: "the export download, handed to the api (web/api-handoff.ts)",
    },
    {
        pattern: "/dev/gallery-v2",
        why: "dev gallery, mounted only in local dev",
    },
];

/**
 * What the web served before the TS backend was removed and the api serves now: the deploy routes
 * these paths to the api, so the web has no route for any of them.
 */
export const API_ROUTES: { pattern: string; why: string }[] = [
    { pattern: "/mcp", why: "the MCP endpoint, recorded with the tools" },
    // The discovery documents are recorded with the tools
    // (goldens/oauth/discovery.json).
    {
        pattern: "/.well-known/oauth-authorization-server",
        why: "discovery JSON",
    },
    {
        pattern: "/.well-known/oauth-authorization-server/mcp",
        why: "discovery JSON",
    },
    { pattern: "/.well-known/oauth-protected-resource", why: "discovery JSON" },
    {
        pattern: "/.well-known/oauth-protected-resource/mcp",
        why: "discovery JSON",
    },
    {
        pattern: "/mcp/.well-known/oauth-authorization-server",
        why: "discovery JSON",
    },
    {
        pattern: "/mcp/.well-known/oauth-protected-resource",
        why: "discovery JSON",
    },
];
