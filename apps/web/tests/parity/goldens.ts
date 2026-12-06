// Folds the two eras' recordings into the golden files under
// apps/api/tests/parity/goldens/:
//
//   <tool>.json                      one per tool: its tools/list entry for each
//                                    viewer, and every call with its outcome and
//                                    the rows it changed, in both eras
//   lists/<viewer>.json              the viewer's whole tools/list (order, size),
//                                    resources/list and every resources/read
//   domains/<domain>/tool_schemas.json   advertised input and output schemas of
//                                    the domain's tools, per token kind
//   oauth/discovery.json             the discovery documents and the /register body
//   oauth/token-use.json             every access token at the end (secret masked): its last_used_at
//   protocol/handshake.json          the raw answer to initialize / server/discover, per era
//   protocol/lists.json              what each tools/list, resources/list and resources/read
//                                    carries besides its entries (resultType, ttlMs, cacheScope, _meta)
//   protocol/envelope.json           the serverInfo each modern-era result's _meta carries
//
// A value that is the same in both eras is stored once; one that differs is
// stored as `by_era`.
import { createHash } from "node:crypto";
import {
    mkdirSync,
    readdirSync,
    rmSync,
    statSync,
    writeFileSync,
} from "node:fs";
import { join } from "node:path";
import { TOOL_DOMAINS } from "../../../../scripts/parity/domains.js";
import {
    makeNormalizer,
    mintedIds,
    type MintedIds,
    type Normalizer,
} from "./normalize.js";
import type { CallRecording, EraRecording } from "./recorder.js";
import { VIEWERS } from "./recorder.js";

type Json = unknown;

/**
 * A value whose key order is the server's own, and so part of what is
 * recorded: an agent is shown a tool's arguments in the order the server
 * lists them, and the Python api must list them alike. `canonical` writes it
 * as it is, at every depth below.
 */
class Ordered {
    constructor(readonly value: Json) {}
}
export const ordered = (value: Json): Json => new Ordered(value);

/** Canonical text of a value: keys sorted at every depth, except inside `ordered(...)`. */
export function canonical(value: Json): string {
    return JSON.stringify(sortKeys(value), null, 2) + "\n";
}

function sortKeys(value: Json): Json {
    if (value instanceof Ordered) return value.value;
    if (Array.isArray(value)) return value.map(sortKeys);
    if (value && typeof value === "object") {
        return Object.fromEntries(
            Object.entries(value as Record<string, Json>)
                .sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0))
                .map(([k, v]) => [k, sortKeys(v)]),
        );
    }
    return value;
}

/** `value` when every era agrees, else `{ by_era: { era: value } }`. */
function fold<T>(eras: EraRecording[], pick: (e: EraRecording) => T): Json {
    const values = eras.map((e) => pick(e));
    const first = canonical(values[0]);
    if (values.every((v) => canonical(v) === first)) return values[0];
    return {
        by_era: Object.fromEntries(eras.map((e, i) => [e.era, values[i]])),
    };
}

/**
 * What every viewer was answered, stored once when they all got the same, else
 * as `by_viewer`.
 */
function foldViewers(values: [viewer: string, value: Json][]): Json {
    const first = canonical(values[0]![1]);
    if (values.every(([, v]) => canonical(v) === first)) return values[0]![1];
    return { by_viewer: Object.fromEntries(values) };
}

/**
 * The distinct envelopes among `entries`, each with the viewers (and
 * resources) it went to, so a list's `ttlMs` or `cacheScope` that differs
 * for one viewer shows as its own group.
 */
function groupEnvelopes(
    entries: { viewer: string; uri?: string; envelope: Json }[],
): Json {
    const groups = new Map<
        string,
        { envelope: Json; viewers: Set<string>; uris: Set<string> }
    >();
    for (const e of entries) {
        const key = canonical(e.envelope);
        const group = groups.get(key) ?? {
            envelope: e.envelope,
            viewers: new Set<string>(),
            uris: new Set<string>(),
        };
        group.viewers.add(e.viewer);
        if (e.uri) group.uris.add(e.uri);
        groups.set(key, group);
    }
    return ordered(
        [...groups.values()].map((g) => ({
            envelope: g.envelope,
            viewers: [...g.viewers].sort(),
            ...(g.uris.size ? { uris: [...g.uris].sort() } : {}),
        })),
    );
}

// The mask labels an id a recorded call minted as the golden does, so rows that
// differ only in such ids sort the same way in every era and every replay.
function sortRows(
    instant: string,
    rows: Json[],
    minted?: { ids: MintedIds; upTo: number },
): Json[] {
    const mask = makeNormalizer(instant, { numberIds: false, minted });
    return rows
        .map((r) => ({ r, key: JSON.stringify(sortKeys(mask.value(r))) }))
        .sort((a, b) => (a.key < b.key ? -1 : a.key > b.key ? 1 : 0))
        .map((x) => x.r);
}

/** The entries of a store-only ZIP (src/zip.ts writes method 0): name and text. */
export function zipEntries(zip: Buffer): { name: string; text: string }[] {
    const out: { name: string; text: string }[] = [];
    let at = 0;
    while (at + 30 <= zip.length && zip.readUInt32LE(at) === 0x04034b50) {
        const size = zip.readUInt32LE(at + 18);
        const nameLength = zip.readUInt16LE(at + 26);
        const extraLength = zip.readUInt16LE(at + 28);
        const start = at + 30 + nameLength + extraLength;
        out.push({
            name: zip.toString("utf8", at + 30, at + 30 + nameLength),
            text: zip.toString("utf8", start, start + size),
        });
        at = start + size;
    }
    return out;
}

/**
 * A stored archive as its files, so a golden shows what the export holds. An
 * archive deleted with its owner's account (delete_account) is unpacked too:
 * the ZIP's own bytes carry the real day in their DOS date, which the
 * normalizer cannot reach inside hex.
 */
function unpackArchives(rows: Record<string, Json[]> | undefined) {
    if (!rows) return rows;
    const unpack = (list: Json[]) =>
        list.map((row) => {
            const { archive_hex, ...rest } = row as Record<string, unknown>;
            return {
                ...rest,
                files: zipEntries(Buffer.from(String(archive_hex), "hex")),
            };
        });
    return {
        ...rows,
        ...(rows.inserted ? { inserted: unpack(rows.inserted) } : {}),
        ...(rows.deleted ? { deleted: unpack(rows.deleted) } : {}),
    };
}

/**
 * The rows a call or a page request changed (`diffSnapshots`), as a golden
 * keeps them: each table's inserted, updated and deleted rows sorted by their
 * content, then ids and clock values normalized with `n`. The tool recorder and
 * the page recorder both use it, so a page's rows are written exactly the way a
 * tool call's are.
 */
export function normalizeRows(
    changed: Record<string, unknown>,
    n: Normalizer,
    instant: string,
    minted?: { ids: MintedIds; upTo: number },
): Record<string, Json> {
    const rows: Record<string, Json> = {};
    for (const [tbl, rawDiff] of Object.entries(changed) as [
        string,
        Record<string, Json[]>,
    ][]) {
        const diff =
            tbl === "export_archives"
                ? (unpackArchives(rawDiff) as Record<string, Json[]>)
                : rawDiff;
        rows[tbl] = {
            ...(diff.inserted
                ? { inserted: sortRows(instant, diff.inserted, minted) }
                : {}),
            ...(diff.updated
                ? { updated: sortRows(instant, diff.updated, minted) }
                : {}),
            ...(diff.deleted
                ? { deleted: sortRows(instant, diff.deleted, minted) }
                : {}),
        };
    }
    return n.value(rows);
}

/**
 * The stable id of each call, by its index in calls.ts: `<tool>#<k>`, the k-th
 * call of the tool, as its golden names it.
 */
export function stableCallIds(tools: readonly string[]): string[] {
    const seen = new Map<string, number>();
    return tools.map((tool) => {
        const k = (seen.get(tool) ?? 0) + 1;
        seen.set(tool, k);
        return `${tool}#${k}`;
    });
}

/**
 * One call, normalized on its own so a golden does not depend on the calls
 * before it: an id an earlier call minted is named by that call, and a
 * derived key keeps its digest (the recording runs at one frozen instant).
 */
function normalizeCall(
    call: CallRecording,
    instant: string,
    minted: MintedIds,
) {
    const labels = { ids: minted, upTo: call.index };
    const n = makeNormalizer(instant, { minted: labels, rawDigests: true });
    // Ids are numbered in this order: the arguments, the outcome, the rows.
    const args = n.value(call.args);
    const outcome = n.value(call.outcome);
    const changed = normalizeRows(call.rows, n, instant, labels);
    return { args, outcome, rows: changed };
}

/** A tool's advertised schemas, each in the server's own key order. */
function schemaOf(tool: Record<string, Json>) {
    return {
        inputSchema: tool.inputSchema ? ordered(tool.inputSchema) : null,
        outputSchema: tool.outputSchema ? ordered(tool.outputSchema) : null,
    };
}

export async function writeGoldens(
    eras: EraRecording[],
    out: string,
    instant: string,
): Promise<void> {
    // Clear what an earlier recording wrote, and nothing else.
    mkdirSync(out, { recursive: true });
    for (const name of readdirSync(out)) {
        const path = join(out, name);
        if (statSync(path).isFile() && name.endsWith(".json")) rmSync(path);
        else if (["lists", "domains", "oauth", "protocol"].includes(name))
            rmSync(path, { recursive: true, force: true });
    }

    const toolNames = [
        ...new Set(eras[0]!.calls.map((c) => c.spec.tool)),
    ].sort();
    const mask = makeNormalizer(instant);
    const minted = mintedIds(
        stableCallIds(eras[0]!.calls.map((c) => c.spec.tool)),
    );
    const written: string[] = [];
    const domainSchemas = new Map<string, Record<string, Json>>();

    for (const tool of toolNames) {
        const domain = TOOL_DOMAINS[tool];
        if (!domain)
            throw new Error(
                `no domain for tool ${tool} (scripts/parity/domains.ts)`,
            );

        // tools/list entries, per viewer
        const list: Record<string, Json> = {};
        for (const v of VIEWERS) {
            list[v.id] = fold(eras, (e) => {
                const entry = (
                    e.viewers[v.id]!.tools as Record<string, Json>[]
                ).find((t) => t.name === tool);
                return entry === undefined ? null : ordered(entry);
            });
        }

        // calls
        const calls: Json[] = [];
        let seq = 0;
        for (const [i, call] of eras[0]!.calls.entries()) {
            if (call.spec.tool !== tool) continue;
            seq += 1;
            const perEra = eras.map((e) =>
                normalizeCall(e.calls[i]!, instant, minted),
            );
            calls.push({
                id: `${tool}#${seq}`,
                as: call.spec.as,
                expect: call.spec.expect,
                ...(call.spec.flags ? { flags: call.spec.flags } : {}),
                ...(call.spec.switches ? { switches: call.spec.switches } : {}),
                // The spec, not the resolved arguments: the replay resolves it
                // against its own frozen clock.
                spec: call.spec.args,
                ...(call.spec.save ? { save: call.spec.save } : {}),
                // What the result carries besides the tool's own payload.
                envelope: fold(eras, (e) =>
                    e.calls[i]!.envelope ? ordered(e.calls[i]!.envelope) : null,
                ),
                args: fold(eras, (_e) => perEra[eras.indexOf(_e)]!.args),
                outcome: fold(eras, (_e) => perEra[eras.indexOf(_e)]!.outcome),
                rows: fold(eras, (_e) => perEra[eras.indexOf(_e)]!.rows),
            });
        }
        writeFileSync(
            join(out, `${tool}.json`),
            canonical({ tool, domain, list, calls }),
        );
        written.push(`${tool}.json`);

        // tool_schemas.json per domain, per token kind
        const kinds: Record<string, Json> = {
            household: schemaOf(
                (
                    eras[0]!.viewers.household!.tools as Record<string, Json>[]
                ).find((t) => t.name === tool) ?? {},
            ),
            user: schemaOf(
                (eras[0]!.viewers.owner!.tools as Record<string, Json>[]).find(
                    (t) => t.name === tool,
                ) ?? {},
            ),
        };
        const bucket = domainSchemas.get(domain) ?? {};
        bucket[tool] = kinds;
        domainSchemas.set(domain, bucket);
    }

    // The tools only a flag shows (the sharing tools) are in no flags-off list;
    // their schemas come from the viewers that have them (flags on).
    for (const [domain, tools] of domainSchemas) {
        mkdirSync(join(out, "domains", domain), { recursive: true });
        writeFileSync(
            join(out, "domains", domain, "tool_schemas.json"),
            canonical({ domain, tools }),
        );
    }

    // viewer lists
    mkdirSync(join(out, "lists"), { recursive: true });
    for (const v of VIEWERS) {
        const body = fold(eras, (e) => {
            const rec = e.viewers[v.id]!;
            const tools = rec.tools as { name: string }[];
            return {
                viewer: v.id,
                actor: v.actor,
                flags: v.flags,
                tool_count: tools.length,
                tool_names: tools.map((t) => t.name),
                tools_list_chars: JSON.stringify(tools).length,
                // The hash of the entries as the server wrote them (compact
                // JSON, its key order), so a port's list is byte-equal or not.
                tools_list_sha256: createHash("sha256")
                    .update(JSON.stringify(tools))
                    .digest("hex"),
                resources: ordered(rec.resources),
                // The two text resources carry dates and times; the widget
                // entries are a hash and a size.
                reads: makeNormalizer(instant).value(rec.reads),
            };
        });
        writeFileSync(join(out, "lists", `${v.id}.json`), canonical(body));
    }

    // The protocol envelope each era puts on every result
    mkdirSync(join(out, "protocol"), { recursive: true });
    writeFileSync(
        join(out, "protocol", "envelope.json"),
        canonical(
            Object.fromEntries(
                eras.map((e) => [
                    e.era,
                    e.envelopes.length === 0
                        ? null
                        : e.envelopes.map((x) =>
                              mask.value(JSON.parse(x) as Json),
                          ),
                ]),
            ),
        ),
    );

    // The handshake and each list's envelope, raw from the wire, per era: what
    // an agent reads first (`instructions`, `capabilities`) and what a client
    // caches by (`ttlMs`, `cacheScope`).
    writeFileSync(
        join(out, "protocol", "handshake.json"),
        canonical(
            Object.fromEntries(
                eras.map((e) => [
                    e.era,
                    foldViewers(
                        VIEWERS.map((v) => [
                            v.id,
                            ordered(e.viewers[v.id]!.handshake),
                        ]),
                    ),
                ]),
            ),
        ),
    );
    writeFileSync(
        join(out, "protocol", "lists.json"),
        canonical(
            Object.fromEntries(
                eras.map((e) => [
                    e.era,
                    Object.fromEntries(
                        (
                            [
                                "tools/list",
                                "resources/list",
                                "resources/read",
                            ] as const
                        ).map((kind) => [
                            kind,
                            groupEnvelopes(
                                VIEWERS.flatMap((v) => {
                                    const seen =
                                        e.viewers[v.id]!.envelopes[kind];
                                    return (seen as unknown[]).map((x) =>
                                        kind === "resources/read"
                                            ? {
                                                  viewer: v.id,
                                                  uri: (x as { uri: string })
                                                      .uri,
                                                  envelope: (
                                                      x as { envelope: Json }
                                                  ).envelope,
                                              }
                                            : { viewer: v.id, envelope: x },
                                    );
                                }),
                            ),
                        ]),
                    ),
                ]),
            ),
        ),
    );

    // OAuth discovery
    mkdirSync(join(out, "oauth"), { recursive: true });
    writeFileSync(
        join(out, "oauth", "discovery.json"),
        canonical(fold(eras, (e) => mask.value(e.oauth))),
    );
    writeFileSync(
        join(out, "oauth", "token-use.json"),
        canonical(fold(eras, (e) => mask.value(e.tokens))),
    );
    console.log(
        `wrote ${written.length} tool goldens, ${domainSchemas.size} tool_schemas.json, ${VIEWERS.length} viewer lists to ${out}`,
    );
}
