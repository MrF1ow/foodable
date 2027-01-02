// The committed tool goldens: what they hold, and that they agree with the call
// list and the tool snapshot. goldens-fresh.test.ts checks they are still what
// the server does.
import { describe, expect, test } from "bun:test";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";
import { CALLS } from "../../../../scripts/parity/calls.js";
import { TOOL_DOMAINS } from "../../../../scripts/parity/domains.js";
import { TOOL_ACTIONS } from "../../src/view/lib/permissions.js";

// `AGENT_ACTIONS_OFF_TEXT` as apps/server/src/mcp/shared.ts said it at d3bb0311.
const AGENT_ACTIONS_OFF_TEXT_AT_D3BB0311 =
    "Any agent can delete is Off in Settings › AI connections. " +
    "Ask the household owner to turn it on for everyone's agents, or make this change in the app. " +
    "Nothing was changed.";
import { requirements } from "./role-rules.js";
import { seedId } from "./spec.js";
import {
    API_ONLY_TOOLS,
    GOLDENS,
    GUARDED_SINCE_RECORDING,
    json,
    walk,
} from "./golden-files.js";

// The recorded tools: the api's snapshot less the tools only the api has.
const SNAPSHOT: string[] = json<string[]>(
    join(
        import.meta.dir,
        "..",
        "..",
        "..",
        "api",
        "tests",
        "snapshots",
        "tools-list.snapshot.json",
    ),
).filter((tool) => !API_ONLY_TOOLS.includes(tool));
const SHARING = [
    "create_share_link",
    "list_share_links",
    "revoke_share_link",
    "import_shared_recipe",
];
const VIEWERS = ["household", "owner", "admin", "member", "flags-off"];

type Outcome = {
    result?: { isError?: boolean };
    error?: unknown;
};
type Golden = {
    tool: string;
    domain: string;
    list: Record<string, { name?: string } | null | { by_era: unknown }>;
    calls: {
        id: string;
        as: string;
        expect: string;
        flags?: string;
        switches?: unknown;
        spec: unknown;
        save?: unknown;
        outcome: Outcome | { by_era: Record<string, Outcome> };
        rows: unknown;
    }[];
};

/**
 * Where a file keeps the server's own key order instead of sorted keys: what an
 * agent is shown (a tool's entry and schemas, the resources list, the
 * handshake and the list envelopes) and each call's result envelope. A path is
 * the keys and indexes from the file's root.
 */
function keepsServerOrder(rel: string, path: (string | number)[]): boolean {
    if (rel.startsWith("domains/"))
        return path[0] === "tools" && path.length >= 4;
    if (rel.startsWith("lists/")) return path[0] === "resources";
    if (rel === "protocol/handshake.json") return path.length >= 1;
    if (rel === "protocol/lists.json") return path.length >= 2;
    if (rel.includes("/")) return false;
    return (
        (path[0] === "list" && path.length >= 2) ||
        (path[0] === "calls" && path[2] === "envelope")
    );
}

/** The objects in a golden whose keys are not sorted where they should be. */
function unsortedKeys(
    rel: string,
    value: unknown,
    path: (string | number)[] = [],
): string[] {
    if (Array.isArray(value))
        return value.flatMap((v, i) => unsortedKeys(rel, v, [...path, i]));
    if (!value || typeof value !== "object") return [];
    const keys = Object.keys(value);
    const bad =
        !keepsServerOrder(rel, path) &&
        keys.join("\u0000") !==
            [...keys]
                .sort((a, b) => (a < b ? -1 : a > b ? 1 : 0))
                .join("\u0000")
            ? [`${rel}: ${path.join(".")}`]
            : [];
    return [
        ...bad,
        ...Object.entries(value).flatMap(([k, v]) =>
            unsortedKeys(rel, v, [...path, k]),
        ),
    ];
}

const goldenFiles = readdirSync(GOLDENS).filter((f) => f.endsWith(".json"));
const eachEra = (o: Golden["calls"][number]["outcome"]): Outcome[] =>
    "by_era" in o ? Object.values(o.by_era) : [o];
const refused = (o: Outcome) =>
    o.error !== undefined || o.result?.isError === true;

describe("one golden per tool", () => {
    test("102 tool files, the snapshot's tools, and nothing else at the top", () => {
        expect(goldenFiles).toHaveLength(102);
        expect(goldenFiles.map((f) => f.replace(/\.json$/, "")).sort()).toEqual(
            [...SNAPSHOT].sort(),
        );
        // Each is a tool the domain map names.
        expect(goldenFiles.map((f) => f.replace(/\.json$/, "")).sort()).toEqual(
            Object.keys(TOOL_DOMAINS).sort(),
        );
        const entries = readdirSync(GOLDENS);
        expect(entries.filter((e) => !e.endsWith(".json")).sort()).toEqual([
            "domains",
            "lists",
            "oauth",
            "protocol",
        ]);
    });

    test("every file is canonical JSON: two-space indent, a final newline, keys sorted except where the server's own order is the record", () => {
        for (const path of walk(GOLDENS).filter((p) => p.endsWith(".json"))) {
            const text = readFileSync(path, "utf8");
            const rel = relative(GOLDENS, path);
            expect(text).toBe(JSON.stringify(JSON.parse(text), null, 2) + "\n");
            const unsorted = unsortedKeys(rel, JSON.parse(text) as unknown);
            expect(unsorted).toEqual([]);
        }
    });

    test("a golden holds its tool's calls exactly as calls.ts lists them", () => {
        for (const file of goldenFiles) {
            const golden = json<Golden>(join(GOLDENS, file));
            const tool = file.replace(/\.json$/, "");
            expect(golden.tool).toBe(tool);
            expect(golden.domain).toBe(TOOL_DOMAINS[tool]!);
            const specs = CALLS.filter((c) => c.tool === tool);
            expect(golden.calls.map((c) => c.id)).toEqual(
                specs.map((_, i) => `${tool}#${i + 1}`),
            );
            golden.calls.forEach((call, i) => {
                const spec = specs[i]!;
                expect(call.as).toBe(spec.as);
                expect(call.expect).toBe(spec.expect);
                expect(call.spec).toEqual(
                    JSON.parse(JSON.stringify(spec.args)),
                );
                expect(call.flags).toBe(spec.flags);
                expect(call.switches).toEqual(spec.switches);
            });
        }
    });

    test("every call went the way calls.ts says, in both eras", () => {
        const wrong: string[] = [];
        for (const file of goldenFiles) {
            const golden = json<Golden>(join(GOLDENS, file));
            for (const call of golden.calls) {
                for (const outcome of eachEra(call.outcome)) {
                    const isRefused = refused(outcome);
                    if (isRefused !== (call.expect === "refused")) {
                        wrong.push(`${call.id} (${call.expect})`);
                    }
                }
            }
        }
        expect(wrong).toEqual([]);
    });

    test("the two eras answer every call alike (a difference would be stored as by_era)", () => {
        const differs: string[] = [];
        for (const file of goldenFiles) {
            for (const call of json<Golden>(join(GOLDENS, file)).calls) {
                for (const part of [
                    call.outcome,
                    call.rows,
                    call.spec,
                ] as unknown[]) {
                    if (part && typeof part === "object" && "by_era" in part) {
                        differs.push(call.id);
                    }
                }
            }
        }
        expect(differs).toEqual([]);
    });

    test("a call that writes records the rows it changed; a read records none", () => {
        const reads = new Set(
            CALLS.filter((c) => /^(get|list|search)_/.test(c.tool)).map(
                (c) => c.tool,
            ),
        );
        const wrote: string[] = [];
        for (const tool of [
            "log_water",
            "log_weight",
            "create_store",
            "add_recipe_to_grocery",
        ]) {
            const golden = json<Golden>(join(GOLDENS, `${tool}.json`));
            const first = golden.calls.find((c) => c.expect === "ok")!;
            if (Object.keys(first.rows as object).length === 0)
                wrote.push(tool);
        }
        expect(wrote).toEqual([]);
        // A pure read with a plain success changes nothing but its own analytics row.
        const read = json<Golden>(join(GOLDENS, "get_food.json"));
        expect(Object.keys(read.calls[0]!.rows as object)).toEqual([
            "tool_analytics",
        ]);
        expect(reads.has("get_food")).toBe(true);
    });
});

describe("tools/list for the five viewers", () => {
    type ListFile = {
        viewer: string;
        flags: string;
        tool_count: number;
        tool_names: string[];
        tools_list_chars: number;
        resources: { uri: string }[];
        reads: { uri: string; contents?: unknown[]; error?: unknown }[];
    };
    const list = (v: string) =>
        json<ListFile>(join(GOLDENS, "lists", `${v}.json`));

    test("five viewers, each with its own list", () => {
        expect(readdirSync(join(GOLDENS, "lists")).sort()).toEqual(
            VIEWERS.map((v) => `${v}.json`).sort(),
        );
        // Fifteen resources, each read, for every viewer.
        for (const v of VIEWERS) {
            const l = list(v);
            expect(l.resources).toHaveLength(15);
            expect(l.reads.map((r) => r.uri)).toEqual(
                l.resources.map((r) => r.uri),
            );
            expect(
                l.resources.filter((r) => r.uri.startsWith("ui://widget/v2/")),
            ).toHaveLength(13);
            expect(l.resources.map((r) => r.uri)).toContain(
                "nutrition://weekly-summary",
            );
            expect(l.resources.map((r) => r.uri)).toContain(
                "household://weekly-digest",
            );
        }
        // A person reads the text resources; the household's bot has no person to summarize.
        const owner = list("owner").reads.filter((r) =>
            r.uri.includes("weekly"),
        );
        expect(owner.every((r) => r.contents && !r.error)).toBe(true);
        const household = list("household").reads.filter((r) =>
            r.uri.includes("weekly"),
        );
        expect(household.some((r) => r.error)).toBe(true);
    });

    test("the size of each list is recorded, per viewer", () => {
        // Flags on: the snapshot's 102 tools, in its order; flags off: without the
        // four sharing tools.
        for (const v of ["household", "owner", "admin", "member"]) {
            expect(list(v).tool_names).toEqual(SNAPSHOT);
            expect(list(v).tool_count).toBe(102);
        }
        expect(list("flags-off").tool_count).toBe(98);
        expect(list("flags-off").tool_names).toEqual(
            SNAPSHOT.filter((t) => !SHARING.includes(t)),
        );
        for (const v of VIEWERS) {
            expect(list(v).tools_list_chars).toBeGreaterThan(200_000);
            expect(list(v).tools_list_chars).toBeLessThan(260_000);
        }
        // The household token's list is the one the 238,992 budget guards today.
        expect(list("household").tools_list_chars).toBeLessThanOrEqual(238_992);
    });

    test("each tool's golden carries its entry for every viewer that sees it", () => {
        for (const file of goldenFiles) {
            const golden = json<Golden>(join(GOLDENS, file));
            for (const v of VIEWERS) {
                const entry = golden.list[v];
                const expected =
                    v === "flags-off" && SHARING.includes(golden.tool)
                        ? null
                        : golden.tool;
                if (expected === null) expect(entry).toBeNull();
                else expect((entry as { name: string }).name).toBe(expected);
            }
        }
    });
});

describe("tool_schemas.json per domain", () => {
    test("every tool's advertised schemas, once per token kind", () => {
        const seen = new Map<string, { household: unknown; user: unknown }>();
        for (const dir of readdirSync(join(GOLDENS, "domains"))) {
            const file = json<{
                domain: string;
                tools: Record<string, { household: unknown; user: unknown }>;
            }>(join(GOLDENS, "domains", dir, "tool_schemas.json"));
            expect(file.domain).toBe(dir);
            for (const [tool, kinds] of Object.entries(file.tools)) {
                expect(TOOL_DOMAINS[tool]).toBe(dir);
                seen.set(tool, kinds);
            }
        }
        expect([...seen.keys()].sort()).toEqual([...SNAPSHOT].sort());
    });

    test("30 tools advertise another input schema to a household token than to a person", () => {
        let differing = 0;
        for (const dir of readdirSync(join(GOLDENS, "domains"))) {
            const file = json<{
                tools: Record<
                    string,
                    {
                        household: { inputSchema: unknown };
                        user: { inputSchema: unknown };
                    }
                >;
            }>(join(GOLDENS, "domains", dir, "tool_schemas.json"));
            for (const kinds of Object.values(file.tools)) {
                if (
                    JSON.stringify(kinds.household.inputSchema) !==
                    JSON.stringify(kinds.user.inputSchema)
                )
                    differing += 1;
            }
        }
        expect(differing).toBe(30);
    });
});

describe("what an agent is shown keeps the server's own order", () => {
    type ToolEntry = {
        name: string;
        inputSchema: { properties: Record<string, unknown> };
    };
    const entry = (tool: string) =>
        json<Golden>(join(GOLDENS, `${tool}.json`)).list.owner as unknown as
            ToolEntry | undefined;

    // From the wire, not from the recorder: the order the server lists
    // `add_fridge_item`'s arguments (src/mcp/tools/fridge.ts), where the
    // sorted form would start with `amount`.
    const ADD_FRIDGE_ITEM_ARGUMENTS = [
        "location_id",
        "kind",
        "amount",
        "name",
        "barcode",
        "food_id",
        "unit",
        "on_similar",
        "new_food",
    ];

    test("a tool's entry lists its keys as the server writes them", () => {
        expect(Object.keys(entry("add_fridge_item")!)).toEqual([
            "name",
            "title",
            "description",
            "inputSchema",
            "annotations",
            "outputSchema",
        ]);
        expect(Object.keys(entry("add_fridge_item")!.inputSchema)).toEqual([
            "type",
            "$schema",
            "properties",
            "required",
        ]);
    });

    test("the arguments of add_fridge_item are in the server's order in its entry and in tool_schemas.json", () => {
        expect(
            Object.keys(entry("add_fridge_item")!.inputSchema.properties),
        ).toEqual(ADD_FRIDGE_ITEM_ARGUMENTS);
        const schemas = json<{
            tools: Record<
                string,
                Record<string, { inputSchema: ToolEntry["inputSchema"] }>
            >;
        }>(join(GOLDENS, "domains", "kitchen", "tool_schemas.json"));
        for (const kind of ["household", "user"]) {
            expect(
                Object.keys(
                    schemas.tools.add_fridge_item![kind]!.inputSchema
                        .properties,
                ),
            ).toEqual(ADD_FRIDGE_ITEM_ARGUMENTS);
        }
    });

    test("each viewer's list hashes to the entries as stored: the golden keeps the server's bytes, not a re-sorted copy", () => {
        for (const v of VIEWERS) {
            const list = json<{
                tool_names: string[];
                tools_list_sha256: string;
            }>(join(GOLDENS, "lists", `${v}.json`));
            const entries = list.tool_names.map(
                (name) => json<Golden>(join(GOLDENS, `${name}.json`)).list[v],
            );
            expect(
                new Bun.CryptoHasher("sha256")
                    .update(JSON.stringify(entries))
                    .digest("hex"),
            ).toBe(list.tools_list_sha256);
        }
    });

    test("most tools list their arguments in an order that is not alphabetical", () => {
        const sorted = (keys: string[]) =>
            [...keys].sort().join() === keys.join();
        const unsorted = SNAPSHOT.filter((tool) => {
            const props = entry(tool)?.inputSchema.properties;
            return props && !sorted(Object.keys(props));
        });
        expect(unsorted.length).toBeGreaterThan(40);
    });

    test("resources/list entries keep the server's key order", () => {
        const l = json<{ resources: Record<string, unknown>[] }>(
            join(GOLDENS, "lists", "owner.json"),
        );
        const widget = l.resources.find((r) =>
            String(r.uri).startsWith("ui://"),
        )!;
        const keys = Object.keys(widget);
        expect(keys.length).toBeGreaterThan(2);
        expect(keys).not.toEqual([...keys].sort());
    });
});

describe("the protocol an agent speaks is recorded raw", () => {
    const handshake = () =>
        json<
            Record<string, { method: string; result: Record<string, unknown> }>
        >(join(GOLDENS, "protocol", "handshake.json"));
    type Group = { envelope: Record<string, unknown>; viewers: string[] };
    const lists = () =>
        json<Record<string, Record<string, Group[]>>>(
            join(GOLDENS, "protocol", "lists.json"),
        );

    test("2025-11-25: initialize answers protocolVersion, capabilities, serverInfo and instructions, in that order", () => {
        const { method, result } = handshake()["2025-11-25"]!;
        expect(method).toBe("initialize");
        expect(Object.keys(result)).toEqual([
            "protocolVersion",
            "capabilities",
            "serverInfo",
            "instructions",
        ]);
        expect(result.protocolVersion).toBe("2025-11-25");
        expect(result.capabilities).toEqual({
            tools: { listChanged: false },
            resources: { listChanged: false },
        });
        expect(result.serverInfo).toMatchObject({ name: "Foodable" });
    });

    test("2026-07-28: server/discover answers supportedVersions and capabilities, and puts serverInfo in _meta", () => {
        const { method, result } = handshake()["2026-07-28"]!;
        expect(method).toBe("server/discover");
        expect(result.supportedVersions).toEqual(["2026-07-28"]);
        expect(result.capabilities).toEqual({
            tools: { listChanged: false },
            resources: { listChanged: false },
        });
        expect(result.resultType).toBe("complete");
        expect(result.ttlMs).toBe(0);
        expect(result.cacheScope).toBe("private");
        expect(Object.keys(result._meta as object)).toEqual([
            "io.modelcontextprotocol/serverInfo",
        ]);
    });

    test("the server instructions are recorded byte for byte, in both eras, for every viewer", () => {
        // The TS SERVER_INSTRUCTIONS is gone with the drain: the api's
        // tests/mcp/test_identity.py holds its own to this golden.
        const said = new Set<string>();
        for (const era of ["2025-11-25", "2026-07-28"]) {
            const hello = handshake()[era]!;
            // One value for all five viewers, or it would say by_viewer.
            expect(hello).not.toHaveProperty("by_viewer");
            said.add(String(hello.result.instructions));
        }
        expect(said.size).toBe(1);
        expect([...said][0]!.length).toBeGreaterThan(2000);
    });

    test("tools/list in 2026-07-28 carries resultType, ttlMs, cacheScope and _meta; in 2025-11-25 nothing", () => {
        const modern = lists()["2026-07-28"]!["tools/list"]!;
        expect(modern).toHaveLength(1);
        expect(Object.keys(modern[0]!.envelope).slice(0, 3)).toEqual([
            "resultType",
            "ttlMs",
            "cacheScope",
        ]);
        expect(modern[0]!.envelope).toMatchObject({
            resultType: "complete",
            ttlMs: 0,
            cacheScope: "private",
        });
        expect(modern[0]!.envelope).toHaveProperty("_meta");
        expect(modern[0]!.viewers.sort()).toEqual([...VIEWERS].sort());
        expect(lists()["2025-11-25"]!["tools/list"]).toEqual([
            { envelope: {}, viewers: [...VIEWERS].sort() },
        ]);
    });

    test("resources/list and resources/read carry the same envelope fields", () => {
        for (const kind of ["resources/list", "resources/read"]) {
            const [group] = lists()["2026-07-28"]![kind]!;
            expect(group!.envelope).toMatchObject({
                resultType: "complete",
                cacheScope: "private",
            });
            expect(lists()["2025-11-25"]![kind]![0]!.envelope).toEqual({});
        }
    });

    test("each call records its result's own fields: resultType in 2026-07-28, none in 2025-11-25, nothing for a JSON-RPC error", () => {
        let withEnvelope = 0;
        let withoutEnvelope = 0;
        for (const file of goldenFiles) {
            const golden = json<
                Golden & {
                    calls: {
                        envelope:
                            | { by_era: Record<string, unknown> }
                            | null
                            | Record<string, unknown>;
                    }[];
                }
            >(join(GOLDENS, file));
            for (const call of golden.calls) {
                const outcome = eachEra(call.outcome)[0]!;
                if (outcome.error !== undefined) {
                    expect(call.envelope).toBeNull();
                    withoutEnvelope += 1;
                } else {
                    expect(call.envelope).toEqual({
                        by_era: {
                            "2025-11-25": {},
                            "2026-07-28": { resultType: "complete" },
                        },
                    });
                    withEnvelope += 1;
                }
            }
        }
        expect(withEnvelope).toBeGreaterThan(200);
        expect(withoutEnvelope).toBeGreaterThan(0);
    });
});

describe("every write is seen to write", () => {
    // A call that is recorded as ok but changes no row would let a port that
    // never writes pass. The ones listed here write nothing by contract.
    const BY_DESIGN = new Map([
        ["bulk_import_meals#1", "a dry run: it says it writes nothing"],
        [
            "update_recipe#4",
            "blank notes on a recipe whose notes are already empty",
        ],
        ["verify_recipe#4", "a check of a draft that still lacks its steps"],
        [
            "verify_recipe#1",
            "a check of a draft whose recorded problems do not change (#3 removes an unresolved line)",
        ],
        [
            "log_water#28",
            "an idempotent retry: its key and #27's are both stored as U+FFFD",
        ],
    ]);
    type RowDiff = {
        inserted?: unknown[];
        deleted?: unknown[];
        updated?: { changes: Record<string, unknown> }[];
    };
    const changesSomething = (rows: Record<string, RowDiff>) =>
        Object.entries(rows).some(
            ([table, diff]) =>
                table !== "tool_analytics" &&
                ((diff.inserted?.length ?? 0) > 0 ||
                    (diff.deleted?.length ?? 0) > 0 ||
                    (diff.updated ?? []).some((u) =>
                        Object.keys(u.changes).some((c) => c !== "updated_at"),
                    )),
        );

    test("an ok call on a tool that can write changes a row beyond its analytics and updated_at", () => {
        const silent: string[] = [];
        let checked = 0;
        for (const file of goldenFiles) {
            const golden = json<Golden>(join(GOLDENS, file));
            const annotations = (
                golden.list.owner as {
                    annotations?: { readOnlyHint?: boolean };
                }
            ).annotations;
            if (annotations?.readOnlyHint === true) continue;
            for (const call of golden.calls) {
                if (call.expect !== "ok") continue;
                checked += 1;
                if (
                    !changesSomething(call.rows as Record<string, RowDiff>) &&
                    !BY_DESIGN.has(call.id)
                )
                    silent.push(call.id);
            }
        }
        expect(checked).toBeGreaterThan(80);
        expect(silent).toEqual([]);
    });

    test("each call that writes nothing by design still writes nothing (a stale excuse is a bug)", () => {
        for (const id of BY_DESIGN.keys()) {
            const tool = id.replace(/#\d+$/, "");
            const call = json<Golden>(join(GOLDENS, `${tool}.json`)).calls.find(
                (c) => c.id === id,
            )!;
            expect(changesSomething(call.rows as Record<string, RowDiff>)).toBe(
                false,
            );
        }
    });

    test("the settings are set to a value the seed does not have, then put back", () => {
        // Later pairs of the same kind: the admin's zone set to London for a
        // suggested meal at 14:00 local, then put back.
        const later: Record<string, string[]> = {
            set_timezone: ["set_timezone#8", "set_timezone#9"],
        };
        for (const [tool, calls] of [
            ["set_timezone", 2],
            ["set_widget_display", 2],
            ["set_alcohol_tracking", 3],
            ["link_product", 2],
        ] as const) {
            const golden = json<Golden>(join(GOLDENS, `${tool}.json`));
            const writes = golden.calls.filter(
                (c) =>
                    c.expect === "ok" &&
                    changesSomething(c.rows as Record<string, RowDiff>),
            );
            expect(writes.map((c) => c.id)).toEqual([
                ...Array.from({ length: calls }, (_, i) => `${tool}#${i + 1}`),
                ...(later[tool] ?? []),
            ]);
        }
    });
});

describe("the person rule is recorded, not assumed", () => {
    const MIA = seedId("user", 3);
    const ALICE = seedId("user", 1);
    const NOBODY = seedId("user", 4);
    type Call = Golden["calls"][number] & { args: Record<string, unknown> };
    const callsOf = (tool: string) =>
        json<Golden>(join(GOLDENS, `${tool}.json`)).calls as Call[];
    /** The one call of `tool` by `as` with these arguments (`user_id`, `target_member`). */
    const find = (
        tool: string,
        as: string,
        args: Record<string, string | undefined>,
    ): Call => {
        const hits = callsOf(tool).filter(
            (c) =>
                c.as === as &&
                Object.entries(args).every(([k, v]) => c.args[k] === v) &&
                (args.user_id !== undefined || c.args.user_id === undefined) &&
                (args.target_member !== undefined ||
                    c.args.target_member === undefined),
        );
        expect(
            hits.map((c) => c.id),
            `${tool} as ${as} ${JSON.stringify(args)}`,
        ).toHaveLength(1);
        return hits[0]!;
    };
    /** What the call answered, as one text (the same in both eras). */
    const said = (call: Call): string => {
        const outcome = (
            "by_era" in call.outcome
                ? Object.values(call.outcome.by_era)[0]
                : call.outcome
        ) as {
            result?: { content?: { text?: string }[] };
            error?: { message?: string };
        };
        return (
            outcome.result?.content?.map((c) => c.text ?? "").join("\n") ??
            outcome.error?.message ??
            ""
        );
    };
    const wrote = (call: Call) =>
        Object.keys(call.rows as Record<string, unknown>).filter(
            (t) => t !== "tool_analytics",
        );

    test("the bot reads the member it names, and a person's own token reads her as a peer: her day, not the owner's", () => {
        const bot = find("get_meals", "household", { user_id: MIA });
        const peer = find("get_meals", "owner", { user_id: MIA });
        for (const call of [bot, peer]) {
            expect(call.expect).toBe("ok");
            expect(said(call)).toContain("Oatmeal with berries");
            expect(said(call)).not.toContain("Scrambled eggs and toast");
        }
        expect(said(bot)).toBe(said(peer));
        // Her water too: 600 ml, where the owner's day is another number.
        const water = find("get_water", "household", { user_id: MIA });
        expect(said(water)).toContain("600");
        expect(said(water)).toBe(
            said(find("get_water", "owner", { user_id: MIA })),
        );
        // And a member reads the owner's.
        expect(said(find("get_meals", "member", { user_id: ALICE }))).toContain(
            "Imported toast",
        );
    });

    test("the bot's profile read for a member is hers: her time zone, her units, her switches", () => {
        const profile = said(
            find("get_profile", "household", { user_id: MIA }),
        );
        expect(profile).toContain("America/Chicago");
        expect(profile).toContain("kg");
        const time = said(
            find("get_current_time", "household", { user_id: MIA }),
        );
        expect(time).toContain("America/Chicago");
    });

    test("a write for another member is refused: by the bot with the other-person text, by a person's token as oauth_mismatch, and nothing is written", () => {
        for (const tool of ["log_water", "log_meal", "set_timezone"]) {
            const bot = find(tool, "household", { user_id: MIA });
            expect(bot.expect).toBe("refused");
            expect(said(bot)).toContain(
                "An agent can only add, change or delete the entries of the person it acts for.",
            );
            expect(said(bot)).toContain("Ask Mia Member");
            expect(wrote(bot)).toEqual([]);
            const own = find(tool, "owner", { user_id: MIA });
            expect(own.expect).toBe("refused");
            expect(said(own)).toBe(
                "Error: user_id must match the signed-in user",
            );
            expect(wrote(own)).toEqual([]);
        }
    });

    test("someone outside the household is 'not a household member', for a read and a write, by either token", () => {
        const refusals = [
            find("get_meals", "household", { user_id: NOBODY }),
            find("get_meals", "owner", { user_id: NOBODY }),
            find("get_meals", "nohome", { user_id: ALICE }),
            find("log_water", "household", { user_id: NOBODY }),
            find("log_water", "owner", { target_member: NOBODY }),
        ];
        for (const call of refusals) {
            expect(call.expect, call.id).toBe("refused");
            expect(said(call), call.id).toContain("not a household member");
        }
        // The bot must name someone at all.
        expect(
            said(
                callsOf("get_meals").find(
                    (c) => c.as === "household" && c.args.user_id === undefined,
                )!,
            ),
        ).toContain("user_id");
    });

    test("target_member names only the person the agent acts for: another member is refused, the person herself passes", () => {
        const other = find("log_water", "owner", { target_member: MIA });
        expect(other.expect).toBe("refused");
        expect(said(other)).toContain("Ask Mia Member");
        expect(wrote(other)).toEqual([]);
        const self = find("log_water", "owner", { target_member: ALICE });
        expect(self.expect).toBe("ok");
        expect(wrote(self)).toContain("water_log");
        const bot = find("log_meal", "household", {
            user_id: ALICE,
            target_member: ALICE,
        });
        expect(bot.expect).toBe("ok");
        expect(wrote(bot)).toContain("meals");
        const disagree = find("log_water", "owner", {
            user_id: ALICE,
            target_member: MIA,
        });
        expect(said(disagree)).toBe(
            "Error: target_member must match user_id when both are set",
        );
    });

    test("an export deleted with its owner's account is kept as its files, not as the ZIP's bytes (their DOS date is the real day)", () => {
        const leave = json<Golden>(
            join(GOLDENS, "delete_account.json"),
        ).calls.find((c) => c.expect === "ok")!;
        const deleted = (
            leave.rows as {
                export_archives?: {
                    deleted?: {
                        archive_hex?: string;
                        files?: { name: string; text: string }[];
                    }[];
                };
            }
        ).export_archives?.deleted;
        expect(deleted).toHaveLength(1);
        expect(deleted![0]).not.toHaveProperty("archive_hex");
        expect(deleted![0]!.files!.map((f) => f.name)).toContain("meals.csv");
        // Mia's own meals, in her own zone (Chicago), the day as the normalizer writes it.
        const meals = deleted![0]!.files!.find((f) => f.name === "meals.csv")!;
        expect(meals.text).toContain(
            "{{date:+0}} 06:30:00,America/Chicago,breakfast,Oatmeal with berries",
        );
    });

    test("the bot exports a member's data, a person's own token only her own", () => {
        const bot = find("export_all_data", "household", { user_id: MIA });
        expect(bot.expect).toBe("ok");
        expect(wrote(bot)).toContain("export_archives");
        expect(said(find("export_all_data", "owner", { user_id: MIA }))).toBe(
            "Error: user_id must match the signed-in user",
        );
    });
});

describe("alcohol tracking is switched off and on", () => {
    test("the flag itself changes, then comes back, and the unit follows", () => {
        const golden = json<Golden>(join(GOLDENS, "set_alcohol_tracking.json"));
        const changes = golden.calls
            .filter((c) => c.expect === "ok")
            .map(
                (c) =>
                    (
                        c.rows as {
                            profiles?: {
                                updated?: {
                                    changes: Record<string, unknown>;
                                }[];
                            };
                        }
                    ).profiles?.updated?.[0]?.changes,
            )
            .map((ch) => ({
                enabled: ch?.alcohol_tracking_enabled,
                unit: ch?.preferred_drink_unit,
            }));
        expect(changes).toEqual([
            { enabled: [true, false], unit: undefined },
            { enabled: [false, true], unit: ["us", "uk"] },
            { enabled: undefined, unit: ["uk", "us"] },
        ]);
    });
});

// What each call answered and wrote, read from the committed goldens.
describe("the recorded calls say what they answered and wrote", () => {
    type Call = Golden["calls"][number];
    const callsOf = (tool: string) =>
        json<Golden>(join(GOLDENS, `${tool}.json`)).calls;
    const allCalls = () =>
        goldenFiles.flatMap((f) =>
            json<Golden>(join(GOLDENS, f)).calls.map((c) => ({
                ...c,
                tool: f.replace(/\.json$/, ""),
            })),
        );
    /** What the call answered, once per era. */
    const saidIn = (call: Call): string[] =>
        eachEra(call.outcome).map((o) => {
            const out = o as {
                result?: { content?: { text?: string }[] };
                error?: { message?: string };
            };
            return (
                out.result?.content?.map((c) => c.text ?? "").join("\n") ??
                out.error?.message ??
                ""
            );
        });
    /** The tables the call changed besides its analytics, once per era. */
    const wroteIn = (call: Call): string[][] => {
        const rows = call.rows as Record<string, unknown>;
        return (
            "by_era" in rows
                ? Object.values(rows.by_era as Record<string, object>)
                : [rows]
        ).map((r) => Object.keys(r).filter((t) => t !== "tool_analytics"));
    };

    // The role rules, derived from the source (role-rules.ts): a refusal says
    // why, a success wrote something.
    test("a refusal to a role that lacks the right says the rule that refused it; a success for the lowest role that has it wrote", () => {
        const bad: string[] = [];
        for (const r of requirements()) {
            const mine = r.tools.flatMap((tool) =>
                callsOf(tool).filter((c) => c.as === r.role),
            );
            if (r.outcome === "refused") {
                const hit = mine.some(
                    (c) =>
                        c.expect === "refused" &&
                        saidIn(c).every((text) =>
                            r.texts.some((t) => text.toLowerCase().includes(t)),
                        ),
                );
                if (!hit)
                    bad.push(
                        `${r.why}: no ${r.role} call is refused with ${JSON.stringify(r.texts)}`,
                    );
            } else {
                const hit = mine.some(
                    (c) =>
                        c.expect === "ok" &&
                        wroteIn(c).every((tables) => tables.length > 0),
                );
                if (!hit)
                    bad.push(`${r.why}: no ${r.role} call is ok and writes`);
            }
        }
        expect(bad).toEqual([]);
    });

    test("an admin or a member let through a guarded tool leaves an agent_actions row: the guard ran with her own switch On", () => {
        const guarded = new Set(
            Object.keys(TOOL_ACTIONS).filter(
                (t) => !GUARDED_SINCE_RECORDING.includes(t),
            ),
        );
        const through = allCalls().filter(
            (c) =>
                guarded.has(c.tool) &&
                c.expect === "ok" &&
                (c.as === "admin" || c.as === "member") &&
                (c.switches as { person?: string } | undefined)?.person ===
                    "on",
        );
        expect(through.length).toBeGreaterThan(8);
        const skipped = through
            .filter(
                (c) => !wroteIn(c).every((t) => t.includes("agent_actions")),
            )
            .map((c) => c.id);
        expect(skipped).toEqual([]);
    });

    test("the admin's store, the admin's rules for Mia and the admin's household settings are written", () => {
        const wrote = (tool: string, as: string, table: string) =>
            callsOf(tool).some(
                (c) =>
                    c.as === as &&
                    c.expect === "ok" &&
                    wroteIn(c).every((t) => t.includes(table)),
            );
        expect(wrote("create_store", "admin", "grocery_stores")).toBe(true);
        expect(wrote("delete_store", "admin", "grocery_stores")).toBe(true);
        expect(wrote("update_household_config", "admin", "households")).toBe(
            true,
        );
        expect(wrote("set_household_rules", "admin", "person_rules")).toBe(
            true,
        );
        expect(wrote("set_household_rules", "admin", "store_rules")).toBe(true);
        expect(wrote("set_household_rules", "member", "person_rules")).toBe(
            true,
        );
    });

    test("a member acting on the owner's notification is told it is someone else's, and nothing is written", () => {
        for (const tool of [
            "dismiss_notice",
            "snooze_notice",
            "mark_notices_read",
        ]) {
            const refused = callsOf(tool).filter(
                (c) =>
                    c.as === "member" &&
                    c.expect === "refused" &&
                    saidIn(c).every((t) =>
                        t.includes(
                            "That notification belongs to someone else.",
                        ),
                    ),
            );
            expect(refused.length, tool).toBeGreaterThan(0);
            for (const c of refused)
                expect(wroteIn(c), c.id).toEqual(wroteIn(c).map(() => []));
        }
    });

    // The household's switch.
    test("every guarded tool, called with the household's switch Off, answers its own text and writes nothing: no agent_actions row either", () => {
        const off = allCalls().filter(
            (c) =>
                (c.switches as { household?: string } | undefined)
                    ?.household === "off" && c.expect === "refused",
        );
        expect(off.map((c) => c.tool).sort()).toEqual(
            Object.keys(TOOL_ACTIONS)
                .filter((t) => !GUARDED_SINCE_RECORDING.includes(t))
                .sort(),
        );
        for (const c of off) {
            expect(saidIn(c), c.id).toEqual(
                saidIn(c).map(() => AGENT_ACTIONS_OFF_TEXT_AT_D3BB0311),
            );
            expect(wroteIn(c), c.id).toEqual(wroteIn(c).map(() => []));
            // A tool error, not a protocol error.
            for (const o of eachEra(c.outcome))
                expect(o.result?.isError, c.id).toBe(true);
        }
    });

    test("the Off state is recorded for every domain that has a guarded tool", () => {
        const domains = new Set(
            Object.keys(TOOL_ACTIONS)
                .filter((t) => !GUARDED_SINCE_RECORDING.includes(t))
                .map((t) => TOOL_DOMAINS[t]),
        );
        const recorded = new Set(
            allCalls()
                .filter(
                    (c) =>
                        (c.switches as { household?: string } | undefined)
                            ?.household === "off" && c.expect === "refused",
                )
                .map((c) => TOOL_DOMAINS[c.tool]),
        );
        expect(domains.size).toBeGreaterThanOrEqual(8);
        expect([...recorded].sort()).toEqual([...domains].sort());
    });

    test("with the switch Off no notification can be dismissed for everyone; with it On the owner's could", () => {
        const listings = callsOf("list_notices")
            .filter((c) => c.as === "owner" && c.expect === "ok")
            .map((c) => ({
                off:
                    (c.switches as { household?: string } | undefined)
                        ?.household === "off",
                can: eachEra(c.outcome).map(
                    (o) =>
                        (
                            o as {
                                result: {
                                    structuredContent: {
                                        notifications: {
                                            can_dismiss_for_everyone: boolean;
                                        }[];
                                    };
                                };
                            }
                        ).result.structuredContent.notifications.filter(
                            (n) => n.can_dismiss_for_everyone,
                        ).length,
                ),
            }))
            .filter((l) => l.can.every((n) => n >= 0));
        const on = listings.filter((l) => !l.off && l.can.some((n) => n > 0));
        const off = listings.filter((l) => l.off);
        expect(on.length).toBeGreaterThan(0);
        expect(off).toHaveLength(1);
        expect(off[0]!.can).toEqual(off[0]!.can.map(() => 0));
    });

    // A person's own state.
    test("the admin has no goals, tracks no alcohol and hides caffeine: her meals, totals, goals and trends say so", () => {
        for (const tool of [
            "log_meal",
            "update_meal",
            "get_nutrition_summary",
            "get_goal_progress",
            "get_trends",
        ]) {
            const call = callsOf(tool).find(
                (c) => c.as === "admin" && c.expect === "ok",
            );
            expect(call, tool).toBeDefined();
            for (const o of eachEra(call!.outcome)) {
                const sc = (
                    o as {
                        result: { structuredContent: Record<string, unknown> };
                    }
                ).result.structuredContent;
                expect(sc.hidden_nutrients, tool).toEqual(["caffeine"]);
                expect(sc.drink_unit, tool).toBeNull();
                expect(sc.goals, tool).toBeNull();
            }
        }
        for (const tool of ["log_meal", "update_meal"])
            for (const text of saidIn(
                callsOf(tool).find((c) => c.as === "admin")!,
            ))
                expect(text).toContain("No nutrition goals set");
    });

    test("the member has widgets off and goals: the importer is not shown, and her meal answers with her progress", () => {
        const start = callsOf("start_meal_import").find(
            (c) => c.as === "member" && c.expect === "ok",
        )!;
        for (const text of saidIn(start))
            expect(text).toContain("This account has widgets turned off");
        for (const o of eachEra(start.outcome))
            expect(
                (
                    o as {
                        result: {
                            structuredContent: { widgets_enabled: boolean };
                        };
                    }
                ).result.structuredContent.widgets_enabled,
            ).toBe(false);
        // The owner, who has widgets on, is told the importer is open.
        const owner = callsOf("start_meal_import").find(
            (c) => c.as === "owner" && c.expect === "ok",
        )!;
        expect(saidIn(owner)).not.toEqual(saidIn(start));
        const logged = callsOf("log_meal").find(
            (c) => c.as === "member" && c.expect === "ok",
        )!;
        for (const o of eachEra(logged.outcome)) {
            const sc = (
                o as {
                    result: {
                        structuredContent: {
                            has_goals: boolean;
                            hidden_nutrients: string[];
                        };
                    };
                }
            ).result.structuredContent;
            expect(sc.has_goals).toBe(true);
            expect(sc.hidden_nutrients).toEqual([]);
        }
        for (const text of saidIn(logged))
            expect(text).toContain("Daily progress");
    });
});

describe("the OAuth documents", () => {
    // OAuth answers must stay the same bytes, so each response is kept as the client got
    // it: the body text unparsed, the status, and the headers a client acts on.
    type Doc = Record<
        string,
        { status: number; headers: Record<string, string>; body: string }
    >;
    const doc = () => json<Doc>(join(GOLDENS, "oauth", "discovery.json"));
    const body = (key: string) =>
        JSON.parse(doc()[key]!.body) as Record<string, unknown>;

    test("all six discovery documents, a registration and three ways it is refused or preflighted", () => {
        expect(Object.keys(doc()).sort()).toEqual(
            [
                "GET /.well-known/oauth-authorization-server",
                "GET /.well-known/oauth-authorization-server/mcp",
                "GET /.well-known/oauth-protected-resource",
                "GET /.well-known/oauth-protected-resource/mcp",
                "GET /mcp/.well-known/oauth-authorization-server",
                "GET /mcp/.well-known/oauth-protected-resource",
                "OPTIONS /register",
                "POST /register",
                "POST /register (not JSON)",
                "POST /register (redirect outside the allowlist)",
            ].sort(),
        );
    });

    test("each response keeps its raw body, its status and the content-type, CORS and cache headers", () => {
        for (const [key, res] of Object.entries(doc())) {
            expect(typeof res.status).toBe("number");
            expect(typeof res.body).toBe("string");
            expect(typeof res.headers).toBe("object");
            if (key.startsWith("OPTIONS")) continue;
            expect(res.headers["content-type"]).toBe("application/json");
            // CORS: a browser client's origin is answered with itself.
            expect(res.headers["access-control-allow-origin"]).toBe(
                "http://localhost:6274",
            );
            expect(res.headers.vary).toContain("Origin");
        }
        // The text is what the server wrote: compact JSON in its own key order.
        const as = doc()["GET /.well-known/oauth-authorization-server"]!.body;
        expect(
            as.startsWith(
                '{"issuer":"http://parity.local","authorization_endpoint"',
            ),
        ).toBe(true);
        expect(as).not.toContain("\n");
        // Only headers a client acts on are kept, never the time.
        for (const res of Object.values(doc()))
            for (const name of Object.keys(res.headers))
                expect(name).toMatch(
                    /^(content-type|cache-control|vary|access-control-[a-z-]+)$/,
                );
    });

    test("the issuer is the bare origin and both client auth methods are offered", () => {
        const as = body("GET /.well-known/oauth-authorization-server");
        expect(as.issuer).toBe("http://parity.local");
        expect(as.token_endpoint_auth_methods_supported).toEqual([
            "none",
            "client_secret_post",
        ]);
        expect(
            body("GET /.well-known/oauth-protected-resource/mcp").resource,
        ).toBe("http://parity.local/mcp");
    });

    test("/register answers a public client: auth method none, no secret", () => {
        const reg = doc()["POST /register"]!;
        expect(reg.status).toBe(200);
        const parsed = JSON.parse(reg.body) as Record<string, unknown>;
        expect(parsed.token_endpoint_auth_method).toBe("none");
        expect("client_secret" in parsed).toBe(false);
    });

    test("/register refuses a redirect outside the allowlist and a body that is not JSON", () => {
        const bad = doc()["POST /register (redirect outside the allowlist)"]!;
        expect(bad.status).toBe(400);
        expect(bad.body).toBe('{"error":"invalid_redirect_uri"}');
        const notJson = doc()["POST /register (not JSON)"]!;
        expect(notJson.status).toBe(400);
        expect(notJson.body).toBe('{"error":"invalid_client_metadata"}');
    });

    test("a browser's preflight to /register is answered with the methods and reflected headers", () => {
        const pre = doc()["OPTIONS /register"]!;
        expect(pre.status).toBe(204);
        expect(pre.body).toBe("");
        expect(pre.headers["access-control-allow-methods"]).toBe(
            "GET,POST,DELETE,OPTIONS",
        );
        expect(pre.headers["access-control-allow-headers"]).toBe(
            "content-type",
        );
        expect(pre.headers["access-control-max-age"]).toBe("86400");
    });
});

describe("the side effects the calls leave", () => {
    test("every call's analytics row is in its rows, without the real-clock columns", () => {
        const rows = json<{
            calls: { rows: Record<string, { inserted?: object[] }> }[];
        }>(join(GOLDENS, "get_meals.json")).calls.flatMap(
            (c) => c.rows.tool_analytics?.inserted ?? [],
        );
        expect(rows.length).toBeGreaterThan(0);
        for (const row of rows) {
            expect(row).toHaveProperty("tool_name", "get_meals");
            expect(row).toHaveProperty("success");
            expect(row).not.toHaveProperty("invoked_at");
            expect(row).not.toHaveProperty("duration_ms");
        }
    });

    test("delete_account deletes the caller's analytics rows", () => {
        const text = readFileSync(join(GOLDENS, "delete_account.json"), "utf8");
        expect(text).toContain('"tool_analytics"');
        expect(text).toMatch(/"tool_analytics": \{\s+"deleted"/);
    });

    test("each token ends stamped with its last use, and none shows its secret", () => {
        const path = join(GOLDENS, "oauth", "token-use.json");
        const tokens = json<Record<string, unknown>[]>(path);
        expect(tokens.length).toBeGreaterThanOrEqual(3);
        for (const token of tokens) {
            expect(token.last_used_at).toEqual(expect.any(String));
            expect(token.token).toMatch(/^sha256:[0-9a-f]{16}$/);
        }
        expect(readFileSync(path, "utf8")).not.toContain("parity-token");
    });
});

describe("clock values keep the form they were written in", () => {
    // The plan's risk: Python writes `2026-11-30T14:00:00.000000+00:00` where
    // TypeScript writes `...+00:00`, or `Z`. The placeholder must carry the
    // form, or a golden cannot tell them apart.
    const recordings = walk(GOLDENS).filter((p) => p.endsWith(".json"));

    test("no timestamp or month-day placeholder is without its form", () => {
        const bare: string[] = [];
        for (const path of recordings) {
            const text = readFileSync(path, "utf8");
            // An export link's expiry is epoch seconds, written one way only.
            const scrubbed = text.replace(
                /\be1\.[0-9a-f-]{36}\.\{\{ts:[^}]*\}\}/g,
                "",
            );
            for (const m of scrubbed.matchAll(/\{\{(ts|md):([^}]*)\}\}/g)) {
                if (!m[2]!.includes("|")) bare.push(`${path}: ${m[0]}`);
            }
        }
        expect(bare).toEqual([]);
    });

    test("log_water's text says which way its instant is written (a -05:00 rendering would change the golden)", () => {
        const text = readFileSync(join(GOLDENS, "log_water.json"), "utf8");
        // The tool's own sentence, in the form tools/water.ts prints it.
        expect(text).toContain(
            "Water logged: 300 ml at {{ts:+0d 08:59:00|YYYY-MM-DDTHH:MM:SS+00:00}} [id: {{id:log_water#1/0}}]",
        );
        // The same instant written in the household's zone is another golden.
        expect(text).not.toContain(
            "Water logged: 300 ml at {{ts:+0d 08:59:00|YYYY-MM-DDTHH:MM:SS[local hh:mm]}}",
        );
    });

    test("the recordings do hold the forms the app writes", () => {
        const forms = new Set<string>();
        for (const path of recordings) {
            for (const m of readFileSync(path, "utf8").matchAll(
                /\{\{ts:[^}|]*\|([^}]*)\}\}/g,
            ))
                forms.add(m[1]!);
        }
        // Not asserted to be one form: the app writes several, and each is kept.
        expect(forms.size).toBeGreaterThan(1);
    });
});

describe("what is not recorded", () => {
    test("no old-session cookie fixture: the api does not carry nm_site over", () => {
        const fixtures = join(GOLDENS, "..", "..", "fixtures");
        for (const path of walk(fixtures)) {
            const text = readFileSync(path, "utf8");
            expect(text).not.toContain("nm_site");
            expect(text).not.toMatch(/\bv1\.[0-9a-f-]{36}\.\d+\./);
        }
        expect(existsSync(join(fixtures, "passwords.json"))).toBe(true);
    });
});
