// F22: the tables a tool really writes (the call's analytics row, a person's
// rows deleted with their account, a token's last use) are part of what a call
// changed, with the real-clock columns and the token's secret masked.
import { expect, test } from "bun:test";
import { describeDb } from "../../src/db/testing/pg.js";
import { findPgBin } from "../../src/db/testing/pg-temp.js";
import { diffSnapshots, openSnapshotter } from "./snapshot.js";

const pgAvailable = await findPgBin();

describeDb(
    pgAvailable !== null,
    "parity snapshot",
    (getCtx) => {
        test("tool_analytics keeps who, what and how it ended, not when or how long", async () => {
            const { sql, pg, truncateAll } = getCtx();
            await truncateAll();
            const snap = await openSnapshotter(pg.url);
            try {
                const before = await snap.snapshot();
                await sql`
                    insert into public.tool_analytics
                        (user_id, tool_name, success, duration_ms, error_category, invoked_at)
                    values ('u-1', 'get_meals', false, 37, 'unknown', now() - interval '3 days')
                `;
                const diff = diffSnapshots(before, await snap.snapshot());
                const row = diff.tool_analytics?.inserted?.[0];
                expect(row).toMatchObject({
                    user_id: "u-1",
                    tool_name: "get_meals",
                    success: false,
                    error_category: "unknown",
                });
                expect(row).not.toHaveProperty("invoked_at");
                expect(row).not.toHaveProperty("duration_ms");

                const mid = await snap.snapshot();
                await sql`delete from public.tool_analytics where user_id = 'u-1'`;
                const gone = diffSnapshots(mid, await snap.snapshot());
                expect(gone.tool_analytics?.deleted).toHaveLength(1);
            } finally {
                await snap.close();
            }
        });

        test("oauth_tokens shows a token's last use and never its secret", async () => {
            const { sql, pg, truncateAll } = getCtx();
            await truncateAll();
            await sql`
                insert into public.oauth_tokens (token, expires_at, client_id)
                values ('super-secret-token-value', now() + interval '1 day', 'c-1')
            `;
            const snap = await openSnapshotter(pg.url);
            try {
                const before = await snap.snapshot();
                await sql`
                    update public.oauth_tokens
                    set last_used_at = '2026-11-30T14:00:00Z'
                    where token = 'super-secret-token-value'
                `;
                const after = await snap.snapshot();
                const diff = diffSnapshots(before, after);
                const updated = diff.oauth_tokens?.updated;
                expect(updated).toHaveLength(1);
                expect(Object.keys(updated![0]!.changes)).toEqual([
                    "last_used_at",
                ]);
                expect(
                    new Date(
                        updated![0]!.changes.last_used_at![1] as string,
                    ).toISOString(),
                ).toBe("2026-11-30T14:00:00.000Z");
                expect(
                    JSON.stringify([...after.get("oauth_tokens")!]),
                ).not.toContain("super-secret-token-value");
                // Two tokens stay two rows: the masked key still tells them apart.
                await sql`
                    insert into public.oauth_tokens (token, expires_at)
                    values ('another-secret', now() + interval '1 day')
                `;
                expect((await snap.snapshot()).get("oauth_tokens")!.size).toBe(
                    2,
                );
            } finally {
                await snap.close();
            }
        });
    },
    { actor: null },
);
