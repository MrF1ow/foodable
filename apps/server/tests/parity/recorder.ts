// One era's recording: the five viewers' tools/list and resources, then every
// call in scripts/parity/calls.ts in order, each with the rows it changed.
// Runs in its own process (record.ts spawns one per era) so no in-memory cache
// carries from one era into the next.
import { SQL } from "bun";
import { createHash } from "node:crypto";
import {
    CALLS,
    type Actor,
    type CallSpec,
} from "../../../../scripts/parity/calls.js";
import { createParityDatabase } from "./database.js";
import { ERAS, openSession, type Era, type McpSession } from "./mcp-driver.js";
import { installNetworkStub } from "./network.js";
import { pick, resolveSpec, type Saved } from "./spec.js";
import { diffSnapshots, openSnapshotter } from "./snapshot.js";
import { applySwitches } from "./switches.js";

export const TOKENS: Record<Actor, string> = {
    owner: "parity-token-owner",
    admin: "parity-token-admin",
    member: "parity-token-member",
    nohome: "parity-token-nohome",
    household: "nt_hh_parity-household-token",
};

/** The five recorded viewers of tools/list and resources/list. */
export const VIEWERS = [
    { id: "household", actor: "household", flags: "on" },
    { id: "owner", actor: "owner", flags: "on" },
    { id: "admin", actor: "admin", flags: "on" },
    { id: "member", actor: "member", flags: "on" },
    { id: "flags-off", actor: "owner", flags: "off" },
] as const satisfies readonly {
    id: string;
    actor: Actor;
    flags: "on" | "off";
}[];

export type ViewerRecording = {
    /** tools/list entries as the server wrote them (its own key order). */
    tools: unknown[];
    resources: unknown[];
    reads: unknown[];
    /** The raw answer to the handshake: `initialize` (2025-11-25) or `server/discover` (2026-07-28). */
    handshake: { method: string; result: unknown };
    /** What each list page and each resources/read carries besides its entries: `resultType`, `ttlMs`, `cacheScope`, `_meta`. */
    envelopes: {
        "tools/list": unknown[];
        "resources/list": unknown[];
        "resources/read": { uri: string; envelope: unknown }[];
    };
};

export type CallRecording = {
    index: number;
    outcome: Record<string, unknown>;
    rows: Record<string, unknown>;
    spec: CallSpec;
    args: unknown;
    /**
     * The result's own fields besides the tool's payload (`content`,
     * `structuredContent`, `isError`, `_meta`), as the wire has them:
     * `resultType` in the 2026-07-28 era. `null` when the call was a JSON-RPC
     * error, which the outcome already holds.
     */
    envelope: Record<string, unknown> | null;
};

export type EraRecording = {
    era: Era;
    instant: string;
    viewers: Record<string, ViewerRecording>;
    calls: CallRecording[];
    /** The discovery documents and the /register response (Q37). */
    oauth: Record<string, unknown>;
    /**
     * Every access token as it stands at the end, secret masked: the bearer
     * check stamps `last_used_at` as a session opens, outside any one call's
     * rows, so the end state is where a port that never stamps shows.
     */
    tokens: Record<string, unknown>[];
    /** The protocol envelope a modern-era result carries, as seen (one entry when stable). */
    envelopes: string[];
};

// The 2026-07-28 era puts the server's identity in every result's _meta. It is
// the protocol's, not the tool's: recorded once per era, not in each outcome.
const SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo";

function stripEnvelope(
    result: Record<string, unknown>,
    _era: Era,
    seen: Set<string>,
): Record<string, unknown> {
    const meta = result._meta as Record<string, unknown> | undefined;
    if (!meta || !(SERVER_INFO_KEY in meta)) return result;
    seen.add(JSON.stringify(meta[SERVER_INFO_KEY]));
    const { [SERVER_INFO_KEY]: _dropped, ...rest } = meta;
    const { _meta: _old, ...others } = result;
    return Object.keys(rest).length ? { ...others, _meta: rest } : others;
}

/** A tool result's own fields besides the tool's payload, in the server's order. */
const PAYLOAD_KEYS = new Set([
    "content",
    "structuredContent",
    "isError",
    "_meta",
]);
function resultEnvelope(result: Record<string, unknown>) {
    return Object.fromEntries(
        Object.entries(result).filter(([key]) => !PAYLOAD_KEYS.has(key)),
    );
}

const DISCOVERY_PATHS = [
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
    "/mcp/.well-known/oauth-protected-resource",
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-authorization-server/mcp",
    "/mcp/.well-known/oauth-authorization-server",
];

// What a client acts on; the date and the security headers are not part of it.
const OAUTH_HEADERS =
    /^(content-type|cache-control|vary|access-control-[a-z-]+)$/;

function sha256(text: string): string {
    return createHash("sha256").update(text).digest("hex");
}

export async function recordEra(
    era: Era,
    instant: string,
): Promise<EraRecording> {
    const uninstall = installNetworkStub();
    const db = await createParityDatabase(instant);
    // The app reads these when it first needs them.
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
    });
    const { app } = await import("../../src/index.js");
    // The web hands /register, /authorize, /approve and /token to the api since
    // P15 (`web/api-handoff.ts`). These goldens are TypeScript's answers, the
    // ones the api is held to, so the hand-off reaches TypeScript's own OAuth
    // router in this process, and the web's middleware frames each answer as
    // it did when the web served them itself.
    const { Hono } = await import("hono");
    const { createOAuthRouter } = await import("../../src/oauth.js");
    const { setApiFetchForTests } = await import("../../src/web/api.js");
    const tsOAuth = new Hono().route("/", createOAuthRouter());
    const toTsOAuth = async (
        input: Parameters<typeof globalThis.fetch>[0],
        init?: Parameters<typeof globalThis.fetch>[1],
    ): Promise<Response> =>
        tsOAuth.fetch(
            input instanceof Request ? input : new Request(String(input), init),
        );
    setApiFetchForTests(toTsOAuth as typeof globalThis.fetch);
    const flagsMod = await import("../../src/flags.js");
    const idsMod = await import("../../src/domain/ids.js");
    const owner = new SQL(db.ownerUrl, { prepare: false, max: 4 });
    const appSql = new SQL(db.appUrl, { prepare: false, max: 4 });
    const sqlMod = await import("../../src/db/sql.js");
    sqlMod.pairAppSqlForTests(owner, appSql);
    sqlMod.setSqlForTests(owner);

    // The limiter's windows follow the wall clock, which a recording must not:
    // give it a clock of its own that moves two minutes a call, so no run trips
    // the 60-a-minute limit and the limiter itself still runs.
    const limiter = await import("../../src/rate-limit.js");
    let limiterNow = Date.now();
    limiter.setRateLimitStore(
        limiter.createMemoryRateLimitStore({ now: () => limiterNow }),
    );
    const tick = () => {
        limiterNow += 120_000;
    };

    const flags = (state: "on" | "off") =>
        flagsMod.setFlagsForTests(
            flagsMod.createMemoryFlags({
                ...flagsMod.defaultFlags(),
                "mcp-share-links": state === "on",
            }),
        );

    const snapshotter = await openSnapshotter(db.ownerUrl);
    const sessions = new Map<string, McpSession>();
    async function session(actor: Actor, state: "on" | "off") {
        const key = `${actor}:${state}`;
        let s = sessions.get(key);
        if (!s) {
            flags(state);
            s = await openSession(app, TOKENS[actor], era);
            sessions.set(key, s);
        }
        return s;
    }

    try {
        // ---- viewers
        const viewers: Record<string, ViewerRecording> = {};
        for (const v of VIEWERS) {
            flags(v.flags);
            tick();
            const s = await openSession(app, TOKENS[v.actor], era);
            const handshake = s.wire.find(
                (x) =>
                    x.method === "initialize" || x.method === "server/discover",
            );
            if (!handshake?.message?.result)
                throw new Error(`no handshake answer for ${v.id} (${era})`);
            const toolList = await s.listTools();
            const resourceList = await s.listResources();
            const tools = toolList.items;
            const resources = resourceList.items as { uri: string }[];
            const readEnvelopes: { uri: string; envelope: unknown }[] = [];
            const reads: unknown[] = [];
            for (const r of resources) {
                let read: {
                    contents: {
                        uri: string;
                        mimeType?: string;
                        text?: string;
                        blob?: string;
                        _meta?: unknown;
                    }[];
                };
                try {
                    const mark = s.wire.length;
                    read = (await s.readResource(r.uri)) as typeof read;
                    await s.settled();
                    const { contents: _c, ...envelope } =
                        s.wire
                            .slice(mark)
                            .find((x) => x.method === "resources/read")?.message
                            ?.result ?? {};
                    readEnvelopes.push({ uri: r.uri, envelope });
                } catch (err) {
                    // A household token has no person to summarize: the
                    // refusal is part of the recording.
                    const e = err as { code?: unknown; message?: string };
                    reads.push({
                        uri: r.uri,
                        error: {
                            code: e.code ?? null,
                            message: e.message ?? String(err),
                        },
                    });
                    continue;
                }
                reads.push({
                    uri: r.uri,
                    contents: read.contents.map((c) =>
                        r.uri.startsWith("ui://")
                            ? {
                                  uri: c.uri,
                                  mimeType: c.mimeType,
                                  _meta: c._meta,
                                  sha256: sha256(c.text ?? c.blob ?? ""),
                                  chars: (c.text ?? c.blob ?? "").length,
                              }
                            : c,
                    ),
                });
            }
            viewers[v.id] = {
                tools,
                resources,
                reads,
                handshake: {
                    method: handshake.method,
                    result: handshake.message.result,
                },
                envelopes: {
                    "tools/list": toolList.envelopes,
                    "resources/list": resourceList.envelopes,
                    "resources/read": readEnvelopes,
                },
            };
            await s.close();
        }

        // ---- calls
        const saved: Saved = {};
        const calls: CallRecording[] = [];
        const envelopes = new Set<string>();
        // Rows whose id came from a SQL default (clock.sql names those with
        // version nibble 0) rather than newId(): the writers P2 lists.
        const defaultIds = new Map<string, Set<string>>();
        for (const [index, spec] of CALLS.entries()) {
            const args = resolveSpec(spec.args, instant, saved) as Record<
                string,
                unknown
            >;
            const state = spec.flags ?? "on";
            const s = await session(spec.as, state);
            flags(state);
            tick();
            idsMod.setParityCall(index);
            await owner`update public.parity_ids set call = ${index}, n = 0`;
            // The delete switches this call runs under, before its first
            // snapshot and put back after its last.
            const restoreSwitches = await applySwitches(
                owner,
                spec.switches,
                spec.as,
            );
            const before = await snapshotter.snapshot();
            const mark = s.wire.length;
            let outcome: Record<string, unknown>;
            try {
                outcome = {
                    result: stripEnvelope(
                        (await s.callTool(spec.tool, args)) as Record<
                            string,
                            unknown
                        >,
                        era,
                        envelopes,
                    ),
                };
            } catch (err) {
                const e = err as {
                    code?: unknown;
                    message?: string;
                    data?: unknown;
                };
                outcome = {
                    error: {
                        code: e.code ?? null,
                        message: e.message ?? String(err),
                        data: e.data ?? null,
                    },
                };
            }
            await s.settled();
            const answer = s.wire
                .slice(mark)
                .find((x) => x.method === "tools/call")?.message;
            const after = await snapshotter.snapshot();
            await restoreSwitches();
            const result = outcome.result as
                { isError?: boolean; structuredContent?: unknown } | undefined;
            const refused =
                outcome.error !== undefined || result?.isError === true;
            if (refused !== (spec.expect === "refused")) {
                console.error(
                    `  ! ${spec.tool} #${index} (${spec.as}) expected ${spec.expect} but it was ${refused ? "refused" : "ok"}: ${JSON.stringify(outcome).slice(0, 240)}`,
                );
            }
            for (const [name, how] of Object.entries(spec.save ?? {})) {
                const value =
                    typeof how === "string"
                        ? pick(result?.structuredContent, how)
                        : new RegExp(how.text).exec(
                              (
                                  (result as { content?: { text?: string }[] })
                                      ?.content ?? []
                              )
                                  .map((c) => c.text ?? "")
                                  .join("\n"),
                          )?.[1];
                if (value === undefined) {
                    console.error(
                        `  ! ${spec.tool} #${index}: nothing to save as ${name}`,
                    );
                }
                saved[name] = value;
            }
            const after2 = diffSnapshots(before, after);
            for (const [tbl, diff] of Object.entries(after2)) {
                // Every call's analytics row takes its id from the SQL default.
                if (tbl === "tool_analytics") continue;
                for (const row of diff.inserted ?? []) {
                    const hit = Object.entries(row).some(
                        ([col, v]) =>
                            (col === "id" || col.endsWith("_id")) &&
                            typeof v === "string" &&
                            /^[0-9a-f]{8}-[0-9a-f]{4}-0[0-9a-f]{3}-/.test(v),
                    );
                    if (hit) {
                        (
                            defaultIds.get(tbl) ??
                            defaultIds.set(tbl, new Set()).get(tbl)!
                        ).add(spec.tool);
                    }
                }
            }
            calls.push({
                index,
                spec,
                args,
                outcome,
                rows: diffSnapshots(before, after),
                envelope: answer?.result ? resultEnvelope(answer.result) : null,
            });
        }
        for (const [tbl, tools] of defaultIds) {
            console.error(
                `  . default ids: ${tbl} <- ${[...tools].join(", ")}`,
            );
        }
        // ---- OAuth discovery and registration, as a client sees them: the
        // raw body text, the status and the headers a client acts on. A
        // browser-based client (the MCP inspector) sends its Origin.
        const oauth: Record<string, unknown> = {};
        const BROWSER = { origin: "http://localhost:6274" };
        const kept = (res: Response) => ({
            status: res.status,
            headers: Object.fromEntries(
                [...res.headers.entries()].filter(([name]) =>
                    OAUTH_HEADERS.test(name),
                ),
            ),
        });
        for (const path of DISCOVERY_PATHS) {
            tick();
            const res = await app.request(`http://parity.local${path}`, {
                headers: BROWSER,
            });
            oauth[`GET ${path}`] = { ...kept(res), body: await res.text() };
        }
        const register = async (key: string, body: string) => {
            tick();
            const res = await app.request("http://parity.local/register", {
                method: "POST",
                headers: { ...BROWSER, "content-type": "application/json" },
                body,
            });
            oauth[key] = { ...kept(res), body: await res.text() };
        };
        await register(
            "POST /register",
            JSON.stringify({
                client_name: "Parity Agent",
                redirect_uris: ["https://claude.ai/api/mcp/auth_callback"],
            }),
        );
        await register(
            "POST /register (redirect outside the allowlist)",
            JSON.stringify({
                client_name: "Parity Agent",
                redirect_uris: ["https://evil.example/callback"],
            }),
        );
        await register("POST /register (not JSON)", "not json");
        tick();
        const preflight = await app.request("http://parity.local/register", {
            method: "OPTIONS",
            headers: {
                ...BROWSER,
                "access-control-request-method": "POST",
                "access-control-request-headers": "content-type",
            },
        });
        oauth["OPTIONS /register"] = {
            ...kept(preflight),
            body: await preflight.text(),
        };
        const tokens = [
            ...((await snapshotter.snapshot()).get("oauth_tokens") ?? []),
        ]
            .sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0))
            .map(([, row]) => row);
        return {
            era,
            instant,
            viewers,
            calls,
            oauth,
            tokens,
            envelopes: [...envelopes],
        };
    } finally {
        for (const s of sessions.values()) await s.close().catch(() => {});
        await snapshotter.close();
        await owner.close();
        await appSql.close();
        setApiFetchForTests(null);
        uninstall();
        await db.stop();
    }
}

export { ERAS };
