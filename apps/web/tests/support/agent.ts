// An agent's side of the web's database tests: a signed-in agent connection
// (an OAuth access token row, hashed as the api's token endpoint stores it), one MCP
// tool call against the real api's `/mcp`, and an agent action recorded the
// way the api's guard records one, for the AI-connections pages to list.
import type { SQL } from "bun";

/** An access token for `userId`, as the api's OAuth token endpoint stores one. */
export async function agentBearer(
    sql: SQL,
    userId: string,
    clientId = "test-client",
): Promise<string> {
    const token = `test-${crypto.randomUUID()}`;
    await sql`
        insert into public.oauth_tokens (token, user_id, expires_at, client_id)
        values (
            encode(sha256(convert_to(${token}, 'UTF8')), 'hex'),
            ${userId}, now() + interval '1 hour', ${clientId}
        )
    `;
    return token;
}

export type ToolAnswer = {
    status: number;
    /** The tool's text, joined. */
    text: string;
    isError: boolean;
};

/** One `tools/call` on the api's `/mcp`, in the 2025-11-25 era. */
export async function callTool(
    apiUrl: string,
    bearer: string,
    name: string,
    args: Record<string, unknown>,
): Promise<ToolAnswer> {
    const res = await fetch(`${apiUrl}/mcp`, {
        method: "POST",
        headers: {
            accept: "application/json, text/event-stream",
            "content-type": "application/json",
            "mcp-protocol-version": "2025-11-25",
            authorization: `Bearer ${bearer}`,
        },
        body: JSON.stringify({
            jsonrpc: "2.0",
            id: 1,
            method: "tools/call",
            params: { name, arguments: args },
        }),
    });
    const raw = await res.text();
    const body =
        raw.startsWith("event:") || raw.includes("\ndata: ")
            ? raw
                  .split("\n")
                  .filter((line) => line.startsWith("data: "))
                  .map((line) => line.slice("data: ".length))
                  .join("")
            : raw;
    const message = body ? JSON.parse(body) : {};
    const result = message.result ?? {};
    const text = ((result.content ?? []) as { type: string; text?: string }[])
        .map((part) => part.text ?? "")
        .join("\n");
    return {
        status: res.status,
        text: text || (message.error ? String(message.error.message) : ""),
        isError: Boolean(result.isError ?? message.error),
    };
}

/**
 * An agent deleting one grocery line, recorded as the api's guard records it
 * (the whole row captured as `deleted`, undoable for 24 hours from `at`).
 */
export async function seedAgentDeletedLine(
    sql: SQL,
    opts: {
        householdId: string;
        lineId: string;
        memberId: string | null;
        connection: string;
        tool?: string;
        summary: string;
        at?: Date;
    },
): Promise<string> {
    const [captured] = await sql`
        select row_to_json(g) as row from public.grocery_lines g where id = ${opts.lineId}
    `;
    if (!captured) throw new Error(`no grocery line ${opts.lineId}`);
    await sql`delete from public.grocery_lines where id = ${opts.lineId}`;
    const at = opts.at ?? new Date();
    const snapshot = {
        v: 1,
        changes: [{ table: "grocery_lines", op: "deleted", row: captured.row }],
    };
    const [action] = await sql`
        insert into public.agent_actions (
            household_id, member_id, connection, tool, summary, destructive,
            snapshot, undoable, created_at, undo_expires_at
        )
        values (
            ${opts.householdId}, ${opts.memberId}, ${opts.connection},
            ${opts.tool ?? "delete_grocery_line"}, ${opts.summary}, ${true},
            ${snapshot}, ${true}, ${at.toISOString()},
            ${new Date(at.getTime() + 24 * 60 * 60 * 1000).toISOString()}
        )
        returning id::text as id
    `;
    return action.id as string;
}
