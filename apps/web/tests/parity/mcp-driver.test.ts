// The driver keeps what the server wrote, not the client's parsed view of it:
// an agent is shown the server's key order and its envelope fields (`ttlMs`,
// `cacheScope`, `resultType`), and the goldens must pin those (C12, C13).
// A tiny server with a deliberately un-alphabetical tool stands in for the app,
// so the answers are known independently of the recorder.
import { createMcpHandler, McpServer } from "@modelcontextprotocol/server";
import { describe, expect, test } from "bun:test";
import { z } from "zod";
import { ERAS, messageOf, openSession } from "./mcp-driver.js";

const INSTRUCTIONS =
    "First line.\n\n  Indented, with a — dash and a trailing space. ";

const handler = createMcpHandler(
    async () => {
        const server = new McpServer(
            { name: "Tiny", version: "9.9.9" },
            {
                capabilities: {
                    tools: { listChanged: false },
                    resources: { listChanged: false },
                },
                instructions: INSTRUCTIONS,
            },
        );
        server.registerTool(
            "zebra",
            {
                description: "Keys are declared zulu, alpha, mike.",
                inputSchema: z.object({
                    zulu: z.string(),
                    alpha: z.number().optional(),
                    mike: z.boolean().optional(),
                }),
            },
            async () => ({ content: [{ type: "text", text: "ok" }] }),
        );
        return server;
    },
    { legacy: "stateless" },
);
const app = {
    request: (req: Request) =>
        handler.fetch(req, {
            authInfo: { token: "", clientId: "", scopes: [], extra: {} },
        }),
};

describe("the driver keeps the server's own answer", () => {
    test.each([...ERAS])(
        "%s: a tool's arguments stay in the order the server lists them",
        async (era) => {
            const s = await openSession(app, "t", era);
            try {
                const { items } = await s.listTools();
                const tool = items[0] as {
                    inputSchema: { properties: Record<string, unknown> };
                };
                expect(Object.keys(tool.inputSchema.properties)).toEqual([
                    "zulu",
                    "alpha",
                    "mike",
                ]);
            } finally {
                await s.close();
            }
        },
    );

    test("2026-07-28: the list's envelope has resultType, ttlMs and cacheScope, which the client drops", async () => {
        const s = await openSession(app, "t", "2026-07-28");
        try {
            const { envelopes } = await s.listTools();
            expect(envelopes).toHaveLength(1);
            expect(envelopes[0]).toMatchObject({
                resultType: "complete",
                ttlMs: 0,
                cacheScope: "private",
            });
            expect(envelopes[0]).toHaveProperty("_meta");
            // what the client itself hands back has lost resultType
            const parsed = (await s.client.listTools()) as Record<
                string,
                unknown
            >;
            expect(parsed).not.toHaveProperty("resultType");
        } finally {
            await s.close();
        }
    });

    test("2025-11-25: the list's envelope is empty", async () => {
        const s = await openSession(app, "t", "2025-11-25");
        try {
            expect((await s.listTools()).envelopes).toEqual([{}]);
        } finally {
            await s.close();
        }
    });

    test.each([
        ["2026-07-28", "server/discover"],
        ["2025-11-25", "initialize"],
    ] as const)(
        "%s: the handshake is %s, with the instructions byte for byte",
        async (era, method) => {
            const s = await openSession(app, "t", era);
            try {
                const hello = s.wire.find(
                    (x) =>
                        x.method === "initialize" ||
                        x.method === "server/discover",
                );
                expect(hello?.method).toBe(method);
                expect(hello?.message?.result?.instructions).toBe(INSTRUCTIONS);
                expect(hello?.message?.result?.capabilities).toEqual({
                    tools: { listChanged: false },
                    resources: { listChanged: false },
                });
            } finally {
                await s.close();
            }
        },
    );

    test("a call's raw result carries resultType in 2026-07-28 and not in 2025-11-25", async () => {
        const seen: Record<string, string[]> = {};
        for (const era of ERAS) {
            const s = await openSession(app, "t", era);
            try {
                await s.callTool("zebra", { zulu: "z" });
                await s.settled();
                const call = s.wire.find((x) => x.method === "tools/call");
                seen[era] = Object.keys(call?.message?.result ?? {});
            } finally {
                await s.close();
            }
        }
        expect(seen["2026-07-28"]).toContain("resultType");
        expect(seen["2025-11-25"]).not.toContain("resultType");
    });

    test("messageOf reads a plain JSON body and the data of an SSE frame alike", () => {
        const body = '{"jsonrpc":"2.0","id":1,"result":{"b":1,"a":2}}';
        expect(Object.keys(messageOf(body)!.result!)).toEqual(["b", "a"]);
        expect(
            Object.keys(
                messageOf(`event: message\ndata: ${body}\n\n`)!.result!,
            ),
        ).toEqual(["b", "a"]);
        expect(messageOf("")).toBeNull();
    });
});
