// `bun run parity:pages [--out <dir>] [--now <iso>]`
//
// Renders every GET page route (scripts/parity/page-routes.ts) as the owner, a
// member and a signed-in person with no household, at the frozen Monday, and
// writes <out>/pages/<path>.<viewer>.html (normalized), plus a hash of every
// asset the app serves in <out>/assets.json. The public pages (the sign-in page
// and the share links) and the OAuth consent page are also asked for with no
// cookie, as `anon`, and kept in full; every other route is asked for with no
// cookie too, and <out>/signed-out.json holds what it answered (its first line
// and a hash of its body). A route that answers differently
// with `mcp-share-links` on gets a second file, `.flag-on.html`.
//
// A GET can write: the first signed-in page brings a person's notifications up
// to date, /notifications marks what it shows as read, a barcode search fills
// the food cache. The rows each request changed are kept the way a tool call's
// are (the same snapshot, the same exclusions, the same normalizer), in
// `<path>.<viewer>.rows.json` beside the page; a page with no such file wrote
// nothing. They are also why a page depends on the requests before it: see
// "Replaying the pages" in scripts/parity/README.md.
import { createHash } from "node:crypto";
import {
    mkdirSync,
    readdirSync,
    rmSync,
    statSync,
    writeFileSync,
} from "node:fs";
import { dirname, join } from "node:path";
import {
    NOT_PAGES,
    PAGE_ROUTES,
    PAGE_VIEWERS,
    RECORDED_HEADERS,
    SIGNED_IN,
    type PageRoute,
    type PageViewer,
    type ParamValue,
} from "../../../../scripts/parity/page-routes.js";
import { createParityDatabase } from "./database.js";
import { installNetworkStub, OFF_FIXTURES_DIR } from "./network.js";
import { canonical, normalizeRows } from "./goldens.js";
import { makeNormalizer } from "./normalize.js";
import { addDays, localDate, seedId } from "./spec.js";
import { startParityRun } from "./run-guard.js";
import { diffSnapshots, openSnapshotter } from "./snapshot.js";
import { applySwitches } from "./switches.js";

export const DEFAULT_INSTANT = "2026-11-30T14:00:00.000Z";

function arg(name: string): string | undefined {
    const i = process.argv.indexOf(`--${name}`);
    return i === -1 ? undefined : process.argv[i + 1];
}

const instant = arg("now") ?? process.env.PARITY_NOW ?? DEFAULT_INSTANT;
const out = arg("out") ?? join(import.meta.dir);

function label(value: ParamValue): string {
    if (typeof value !== "string") return `${value[0]}-${value[1]}`;
    const clean = value
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "-")
        .replace(/^-|-$/g, "");
    return clean.length > 36
        ? `${clean.slice(0, 30)}-${createHash("sha256").update(value).digest("hex").slice(0, 5)}`
        : clean;
}
function resolved(value: ParamValue): string {
    return typeof value === "string" ? value : seedId(value[0], value[1]);
}

/** Every request of the route table: the path to ask for, the file it is kept in, and who asks. */
export type PageRequest = {
    path: string;
    file: string;
    pattern: string;
    /** Set on a query case: the golden is `<default page>/<name>`. */
    name?: string;
    viewers: readonly PageViewer[];
    /** Headers to record besides the standard set. */
    headers: readonly string[];
    /** The body is kept as its sha256 and length, not its text. */
    bodyHash: boolean;
    /** The delete switch the request runs under, put back after it. */
    switches?: PageRoute["switches"];
};

/**
 * `{client:1}` in a query string is the seed's first client; `{day:2}` is the
 * date two days after the frozen day (`{day:-1}` the day before), as the
 * household's calendar has it.
 */
function withSeedIds(query: string): string {
    return query
        .replace(/\{day:(-?\d+)\}/g, (_m, n: string) =>
            addDays(localDate(new Date(instant)), Number(n)),
        )
        .replace(/\{(\w+):(\d+)\}/g, (_m, kind: string, n: string) =>
            seedId(kind, Number(n)),
        );
}
export function pageRequests(routes: PageRoute[] = PAGE_ROUTES): PageRequest[] {
    const out: PageRequest[] = [];
    for (const route of routes) {
        for (const params of route.params ?? [{}]) {
            const path = route.pattern.replace(/:(\w+)/g, (_m, name: string) =>
                encodeURIComponent(resolved(params[name]!)),
            );
            const file =
                (
                    route.pattern.replace(/:(\w+)/g, (_m, name: string) =>
                        label(params[name]!),
                    ) || "/"
                )
                    .replace(/^\/$/, "/index")
                    .slice(1) + (route.name ? `/${route.name}` : "");
            out.push({
                path: path + withSeedIds(route.query ?? ""),
                file,
                pattern: route.pattern,
                name: route.name,
                viewers: route.viewers ?? SIGNED_IN,
                headers: route.headers ?? [],
                bodyHash: route.bodyHash ?? false,
                ...(route.switches ? { switches: route.switches } : {}),
            });
        }
    }
    return out.sort((a, b) => (a.file < b.file ? -1 : a.file > b.file ? 1 : 0));
}

/** `canonical({})`: what a rows file says when the other flag state wrote rows and this one none. */
const NO_ROWS = "{}\n";

type Rendered = {
    text: string;
    status: number;
    /** The rows the request changed, as a rows file's text; absent when it changed none. */
    rows?: string;
};
/** What a signed-out visitor was answered where the page is not kept in full. */
export type SignedOut = {
    path: string;
    /** The first line of a golden: status and the recorded headers. */
    meta: string;
    body_sha256: string;
    body_bytes: number;
    /** The rows the request changed, normalized; absent when it changed none. */
    rows?: unknown;
};

/** The first line of a golden: how the response answered. */
export function metaLine(res: Response, extra: readonly string[]): string {
    return [
        `status=${res.status}`,
        ...[...RECORDED_HEADERS, ...extra]
            // A redirect names where it goes; no other response has a location.
            .filter((name) => name !== "location" || res.headers.get(name))
            .map((name) => `${name}=${res.headers.get(name) ?? ""}`),
    ].join(" ");
}

async function renderAll(flagOn: boolean): Promise<{
    pages: Map<string, Rendered>;
    signedOut: Map<string, SignedOut>;
    assets: Record<string, { status: number; sha256: string; bytes: number }>;
}> {
    const db = await createParityDatabase(instant);
    Object.assign(process.env, {
        DATABASE_URL: db.ownerUrl,
        DATABASE_APP_URL: db.appUrl,
        FOODABLE_PARITY_RUN: "1",
        FOODABLE_PARITY_NOW: instant,
        FOODABLE_PARITY_IDS: "1",
        OAUTH_CLIENT_ID: "parity-client",
        OAUTH_CLIENT_SECRET: "parity-client-secret",
        SESSION_SECRET: "parity-session-secret-0123456789abcdef",
        OFF_USER_AGENT: "Foodable parity (parity@example.invalid)",
        // Each request comes from its own address (`x-real-ip` below), which the
        // web forwards to the api: the api's sign-in limiter counts on a database
        // clock that never moves, so one shared address would run out.
        CLIENT_IP_SOURCE: "x-real-ip",
    });
    // The web reads its viewer (and the rewired pages) from the api (P15): the
    // real one, on this database, with the same seams. Its background jobs do not
    // run in a parity run, as the web's timers do not here.
    const { startRealApi } = await import("../../src/test-support/real-api.js");
    const api = await startRealApi({
        databaseUrl: db.ownerUrl,
        databaseAppUrl: db.appUrl,
        keepWebApi: true,
        env: {
            FOODABLE_PARITY_RUN: "1",
            FOODABLE_PARITY_NOW: instant,
            FOODABLE_PARITY_IDS: "1",
            OAUTH_CLIENT_ID: "parity-client",
            OAUTH_CLIENT_SECRET: "parity-client-secret",
            SESSION_SECRET: "parity-session-secret-0123456789abcdef",
            OFF_USER_AGENT: "Foodable parity (parity@example.invalid)",
            // The api reads Open Food Facts from the same canned JSON the web's
            // stub serves (network.ts), so the recording reaches no network.
            FOODABLE_PARITY_OFF_DIR: OFF_FIXTURES_DIR,
        },
    });
    process.env.API_URL = api.url;
    const uninstall = installNetworkStub();
    const { app } = await import("../../src/index.js");
    // The four app assets carry `?v=` once something has hashed them. On
    // 767f9128 that was the owner's `authorize/valid`, the web's sign-in page
    // (`renderLoginPage`), before every app page. P15 hands /authorize to the
    // api, so the run hashes the same four here, before the first request, as
    // boot's `warmWidgets` does (not the scanner chunk: the goldens never had it).
    const assetsMod = await import("../../src/web/assets.js");
    await assetsMod.getAppCss();
    await assetsMod.getAppJs();
    await assetsMod.getAppV2Css();
    await assetsMod.getAppV2Js();
    const flagsMod = await import("../../src/flags.js");
    const idsMod = await import("../../src/domain/ids.js");
    const sqlMod = await import("../../src/db/sql.js");
    const limiter = await import("../../src/rate-limit.js");
    const { SQL } = await import("bun");
    const owner = new SQL(db.ownerUrl, { prepare: false, max: 4 });
    const appSql = new SQL(db.appUrl, { prepare: false, max: 4 });
    sqlMod.pairAppSqlForTests(owner, appSql);
    sqlMod.setSqlForTests(owner);
    let limiterNow = Date.now();
    limiter.setRateLimitStore(
        limiter.createMemoryRateLimitStore({ now: () => limiterNow }),
    );
    flagsMod.setFlagsForTests(
        flagsMod.createMemoryFlags({
            ...flagsMod.defaultFlags(),
            "mcp-share-links": flagOn,
        }),
    );
    // The api reads the ui flags from the owner's switches (Settings › Flags).
    if (flagOn) {
        await owner`
            insert into public.feature_flag_values (household_id, name, value)
            select id, 'mcp-share-links', 'true'::jsonb from public.households
        `;
    }
    // Each viewer's session: a `site_sessions` row, as a sign-in leaves.
    const cookies = new Map<string, string>();
    for (const viewer of PAGE_VIEWERS) {
        if (viewer.user !== null) {
            cookies.set(
                viewer.id,
                await api.signIn(seedId("user", viewer.user)),
            );
        }
    }
    // `/logout` revokes the session; the next page is asked for signed in again,
    // as with the stateless `nm_site` cookie the goldens were recorded with.
    // `site_sessions` is not in a snapshot (snapshot.ts), so this is no row.
    const resume = async (
        viewer: (typeof PAGE_VIEWERS)[number],
    ): Promise<void> => {
        const cookie = cookies.get(viewer.id);
        if (!cookie || viewer.user === null) return;
        await api.signIn(
            seedId("user", viewer.user),
            cookie.slice(cookie.indexOf("=") + 1),
        );
    };
    const snapshotter = await openSnapshotter(db.ownerUrl);
    // Each request's rows are what changed since the one before it; nothing
    // else writes between two requests.
    let before = await snapshotter.snapshot();
    const pages = new Map<string, Rendered>();
    const signedOut = new Map<string, SignedOut>();
    const assets: Record<
        string,
        { status: number; sha256: string; bytes: number }
    > = {};
    try {
        let call = 0;
        for (const viewer of PAGE_VIEWERS) {
            // A signed-out viewer sends no cookie at all.
            const cookie = cookies.get(viewer.id);
            const headers: Record<string, string> = cookie ? { cookie } : {};
            for (const req of pageRequests()) {
                // A signed-out visitor is asked for every route; the ones that
                // do not keep a full page are kept as a line and a hash.
                const kept = req.viewers.includes(viewer.id);
                if (!kept && viewer.id !== "anon") continue;
                await resume(viewer);
                limiterNow += 120_000;
                idsMod.setParityCall(call);
                await owner`update public.parity_ids set call = ${call}, n = 0`;
                call += 1;
                // A switch is set before the request's first snapshot and put
                // back after its last: it is never one of the rows it changed.
                const restore = req.switches
                    ? await applySwitches(owner, req.switches, "owner")
                    : null;
                if (restore) before = await snapshotter.snapshot();
                const res = await app.request(
                    `http://parity.local${req.path}`,
                    {
                        headers: {
                            ...headers,
                            "x-real-ip": `203.0.${call >> 8}.${call & 255}`,
                        },
                        redirect: "manual",
                    },
                );
                const bytes = new Uint8Array(await res.arrayBuffer());
                refuseServerError(req.path, viewer.id, res.status);
                const after = await snapshotter.snapshot();
                const changed = diffSnapshots(before, after);
                before = after;
                if (restore) {
                    await restore();
                    before = await snapshotter.snapshot();
                }
                const wrote = Object.keys(changed).length > 0;
                const n = makeNormalizer(instant);
                const meta = n.text(metaLine(res, req.headers));
                if (!kept) {
                    const body = n.text(new TextDecoder().decode(bytes));
                    signedOut.set(req.file, {
                        path: n.text(req.path),
                        meta,
                        body_sha256: createHash("sha256")
                            .update(body)
                            .digest("hex"),
                        body_bytes: body.length,
                        ...(wrote
                            ? { rows: normalizeRows(changed, n, instant) }
                            : {}),
                    });
                    continue;
                }
                const body = req.bodyHash
                    ? `sha256=${createHash("sha256").update(bytes).digest("hex")} bytes=${bytes.length}`
                    : n.text(new TextDecoder().decode(bytes));
                // Ids are numbered in this order: the response, then the rows.
                const text = `<!-- parity: ${meta} -->\n${body}\n`;
                pages.set(`${req.file}.${viewer.id}`, {
                    status: res.status,
                    text,
                    ...(wrote
                        ? {
                              rows: canonical(
                                  normalizeRows(changed, n, instant),
                              ),
                          }
                        : {}),
                });
            }
        }
        // The assets, once: their bytes are what a later phase must not change.
        if (!flagOn) {
            const assetPaths = NOT_PAGES.filter(
                (r) => r.why === "asset" && !r.pattern.includes(":"),
            ).map((r) => r.pattern);
            for (const path of [
                ...assetPaths,
                "/brand/icon-light.svg",
                "/brand/icon-dark.svg",
            ].sort()) {
                const res = await app.request(`http://parity.local${path}`);
                const bytes = new Uint8Array(await res.arrayBuffer());
                assets[path] = {
                    status: res.status,
                    sha256: createHash("sha256").update(bytes).digest("hex"),
                    bytes: bytes.length,
                };
            }
        }
        return { pages, signedOut, assets };
    } finally {
        await snapshotter.close();
        await api.stop();
        await owner.close();
        await appSql.close();
        uninstall();
        await db.stop();
    }
}

/**
 * A page that answers 5xx is a broken checkout, not a golden: the sign-in
 * page is generated (gitignored) and answers 500 until `bun run gen:pages`.
 */
export function refuseServerError(
    path: string,
    viewer: string,
    status: number,
): void {
    if (status < 500) return;
    throw new Error(
        `GET ${path} as ${viewer} answered ${status}; refusing to record it as a golden. Run \`bun run gen:pages\` (the generated login page is missing without it), then record again.`,
    );
}

function clear(dir: string): void {
    rmSync(dir, { recursive: true, force: true });
    mkdirSync(dir, { recursive: true });
}

if (import.meta.main) {
    // Before anything starts or is written (C25).
    startParityRun("parity:pages");
    const flagState = arg("flag");
    if (flagState) {
        // A child: one flag state, written to a scratch JSON.
        const { pages, signedOut, assets } = await renderAll(
            flagState === "on",
        );
        writeFileSync(
            arg("partial")!,
            JSON.stringify({
                pages: [...pages],
                signedOut: [...signedOut],
                assets,
            }),
        );
        process.exit(0);
    }
    // A fresh process per flag state, so no cache carries between them.
    const { mkdtempSync, readFileSync } = await import("node:fs");
    const { tmpdir } = await import("node:os");
    const scratch = mkdtempSync(join(tmpdir(), "parity-pages-"));
    try {
        const parts: Record<
            string,
            {
                pages: [string, Rendered][];
                signedOut: [string, SignedOut][];
                assets: Record<string, unknown>;
            }
        > = {};
        for (const state of ["off", "on"]) {
            const partial = join(scratch, `${state}.json`);
            const child = Bun.spawn(
                [
                    process.execPath,
                    "--no-env-file",
                    import.meta.path,
                    "--flag",
                    state,
                    "--now",
                    instant,
                    "--partial",
                    partial,
                ],
                {
                    stdout: "inherit",
                    stderr: "inherit",
                    cwd: join(import.meta.dir, "..", ".."),
                },
            );
            if ((await child.exited) !== 0)
                throw new Error(
                    `rendering pages with the flag ${state} failed`,
                );
            parts[state] = JSON.parse(readFileSync(partial, "utf8"));
        }
        const pagesDir = join(out, "pages");
        clear(pagesDir);
        const off = new Map(parts.off!.pages);
        const on = new Map(parts.on!.pages);
        let files = 0;
        for (const [name, page] of off) {
            const path = join(pagesDir, `${name}.html`);
            mkdirSync(dirname(path), { recursive: true });
            writeFileSync(path, page.text);
            files += 1;
            const flagged = on.get(name);
            if (flagged && flagged.text !== page.text) {
                writeFileSync(
                    join(pagesDir, `${name}.flag-on.html`),
                    flagged.text,
                );
                files += 1;
            }
            if (page.rows !== undefined) {
                writeFileSync(join(pagesDir, `${name}.rows.json`), page.rows);
                files += 1;
            }
            // The flag changes the rows (not only the page) for this request.
            if (
                flagged &&
                (flagged.rows ?? NO_ROWS) !== (page.rows ?? NO_ROWS)
            ) {
                writeFileSync(
                    join(pagesDir, `${name}.flag-on.rows.json`),
                    flagged.rows ?? NO_ROWS,
                );
                files += 1;
            }
        }
        // Signed out, with the flag off; where the flag changes the answer, that too.
        const signedOffOn = new Map(parts.on!.signedOut);
        const signed: Record<string, SignedOut & { flag_on?: SignedOut }> = {};
        for (const [name, entry] of [...parts.off!.signedOut].sort((a, b) =>
            a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0,
        )) {
            const flagged = signedOffOn.get(name);
            signed[name] =
                flagged && JSON.stringify(flagged) !== JSON.stringify(entry)
                    ? { ...entry, flag_on: flagged }
                    : entry;
        }
        writeFileSync(
            join(out, "signed-out.json"),
            JSON.stringify(signed, null, 2) + "\n",
        );
        writeFileSync(
            join(out, "assets.json"),
            JSON.stringify(parts.off!.assets, null, 2) + "\n",
        );
        console.log(
            `wrote ${files} page goldens, signed-out.json (${Object.keys(signed).length} routes) and assets.json to ${out}`,
        );
        void readdirSync;
        void statSync;
    } finally {
        rmSync(scratch, { recursive: true, force: true });
    }
    process.exit(0);
}
