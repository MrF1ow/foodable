// Drives the composed app's /mcp endpoint the way an agent does: a real v2
// client, a real bearer token, one of the two protocol eras. The URL is never
// dialled; the client's fetch goes straight into the Hono app.
//
// The client hands back a parsed view: it reorders keys and drops what it does
// not know (`resultType`, `ttlMs`, `cacheScope`). What an agent is shown is
// what the server wrote, so every answer is also kept as the server's own JSON
// text (`wire`), read off the response before the client sees it.
import {
    Client,
    StreamableHTTPClientTransport,
} from "@modelcontextprotocol/client";

export const ERAS = ["2026-07-28", "2025-11-25"] as const;
export type Era = (typeof ERAS)[number];

type AppLike = { request(req: Request): Response | Promise<Response> };

/** One JSON-RPC request the client sent and the message the server answered with. */
export type WireExchange = {
    /** The request's JSON-RPC method: `initialize`, `server/discover`, `tools/list`, `tools/call`… */
    method: string;
    status: number;
    /** The server's JSON-RPC response, parsed from its text: keys in the server's own order. */
    message: WireMessage | null;
    /** The response body as the server wrote it (SSE frames included). */
    text: string;
};

export type WireMessage = {
    jsonrpc?: string;
    id?: unknown;
    result?: Record<string, unknown>;
    error?: Record<string, unknown>;
};

/** A list as the server wrote it: the entries, and each page's other fields (`resultType`, `ttlMs`, `cacheScope`, `_meta`). */
export type RawList = {
    items: unknown[];
    envelopes: Record<string, unknown>[];
};

export type McpSession = {
    era: Era;
    client: Client;
    /** Every request this session made, in order, with the server's raw answer. */
    wire: WireExchange[];
    /** tools/list as the server wrote it: every page's tools in the server's key order, and each page's envelope. */
    listTools(): Promise<RawList>;
    /** resources/list, the same way. */
    listResources(): Promise<RawList>;
    readResource(uri: string): Promise<unknown>;
    callTool(name: string, args: Record<string, unknown>): Promise<unknown>;
    /** Wait until every response seen so far has been read off the wire. */
    settled(): Promise<void>;
    close(): Promise<void>;
};

/** The JSON-RPC method of a request body, when it is a request (a notification has no answer to keep). */
function requestMethod(body: unknown): string | null {
    if (typeof body !== "string") return null;
    try {
        const message = JSON.parse(body) as { method?: unknown; id?: unknown };
        return typeof message.method === "string" && message.id !== undefined
            ? message.method
            : null;
    } catch {
        return null;
    }
}

/** The JSON-RPC message in a response body: plain JSON, or the `data:` of its SSE frame. */
export function messageOf(text: string): WireMessage | null {
    const trimmed = text.trim();
    if (trimmed.startsWith("{")) return JSON.parse(trimmed) as WireMessage;
    const data = text
        .split("\n")
        .filter((line) => line.startsWith("data:"))
        .map((line) => line.slice(5).replace(/^ /, ""))
        .join("\n");
    return data ? (JSON.parse(data) as WireMessage) : null;
}

export async function openSession(
    app: AppLike,
    token: string,
    era: Era,
    headers: Record<string, string> = {},
): Promise<McpSession> {
    const wire: WireExchange[] = [];
    const reading: Promise<void>[] = [];
    const transport = new StreamableHTTPClientTransport(
        new URL("http://parity.local/mcp"),
        {
            fetch: async (url, init) => {
                const req = new Request(String(url), init);
                req.headers.set("authorization", `Bearer ${token}`);
                for (const [k, v] of Object.entries(headers))
                    req.headers.set(k, v);
                const method = requestMethod(init?.body);
                const res = await app.request(req);
                if (method) {
                    // Tee the body: the client reads one side, this reads the other.
                    const exchange: WireExchange = {
                        method,
                        status: res.status,
                        message: null,
                        text: "",
                    };
                    wire.push(exchange);
                    const copy = res.clone();
                    reading.push(
                        copy.text().then((text) => {
                            exchange.text = text;
                            exchange.message = messageOf(text);
                        }),
                    );
                }
                return res;
            },
        },
    );
    const client = new Client(
        { name: "parity", version: "0" },
        {
            versionNegotiation: {
                mode: era === "2026-07-28" ? { pin: "2026-07-28" } : "legacy",
            },
        },
    );
    await client.connect(transport);
    const settled = async () => {
        while (reading.length) await Promise.all(reading.splice(0));
    };
    /** Page through a list with the client, and keep what the server wrote for each page. */
    async function list(key: "tools" | "resources"): Promise<RawList> {
        const mark = wire.length;
        let seen = 0;
        let cursor: string | undefined;
        do {
            const params = cursor ? { cursor } : undefined;
            const page = (await (key === "tools"
                ? client.listTools(params)
                : client.listResources(params))) as {
                nextCursor?: string;
                [k: string]: unknown;
            };
            seen += ((page[key] as unknown[] | undefined) ?? []).length;
            cursor = page.nextCursor;
        } while (cursor);
        await settled();
        const results = wire
            .slice(mark)
            .filter((x) => x.method === `${key}/list`)
            .map((x) => x.message?.result ?? {});
        const items = results.flatMap(
            (r) => (r[key] as unknown[] | undefined) ?? [],
        );
        if (items.length !== seen)
            throw new Error(
                `${key}/list: the wire has ${items.length} entries, the client ${seen}`,
            );
        return {
            items,
            envelopes: results.map(({ [key]: _items, ...rest }) => rest),
        };
    }
    return {
        era,
        client,
        wire,
        settled,
        listTools: () => list("tools"),
        listResources: () => list("resources"),
        readResource: (uri) => client.readResource({ uri }),
        callTool: (name, args) => client.callTool({ name, arguments: args }),
        close: async () => {
            await settled();
            await client.close();
        },
    };
}
