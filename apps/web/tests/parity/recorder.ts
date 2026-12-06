// The shape of one era's tool recording: the five viewers' tools/list and
// resources, then every call in scripts/parity/calls.ts in order, each with the
// rows it changed. The goldens under apps/api/tests/parity/goldens/ hold these;
// they were recorded from the TypeScript server, which P18 removed, so nothing
// records them any more (record.ts refuses) and the api is held to them as they
// stand.
import type { Actor, CallSpec } from "../../../../scripts/parity/calls.js";
import { ERAS, type Era } from "./mcp-driver.js";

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
export { ERAS };
