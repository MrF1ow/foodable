// `truncateAll` against the api's background jobs. The api a describe starts
// (`real-api.ts`) runs its jobs on the same database: a job's transaction that
// holds one table and then reads another forms a deadlock with the TRUNCATE of
// every table, and Postgres may pick the TRUNCATE to fail. Production never
// truncates, so this is the tests' own isolation: the helper tries again.
import { SQL } from "bun";
import { expect, test } from "bun:test";
import { findPgBin } from "../../../../scripts/lib/pg/pg-temp.js";
import { describeDb } from "./db.js";
import { seedHousehold } from "./fixtures.js";

const pgAvailable = (await findPgBin()) !== null;

describeDb(pgAvailable, "truncateAll", (getCtx) => {
    test("a TRUNCATE that loses a deadlock to another transaction is run again", async () => {
        const { sql, pg, truncateAll } = getCtx();
        await truncateAll();
        await seedHousehold(sql);
        // The order truncateAll locks the tables in.
        const tables = (
            (await sql`
                select tablename from pg_tables where schemaname = 'public'
            `) as { tablename: string }[]
        ).map((r) => `"public"."${r.tablename}"`);
        const first = tables[0]!;
        const last = tables[tables.length - 1]!;
        const job = new SQL(pg.url, { prepare: false, max: 1 });
        const watch = new SQL(pg.url, { prepare: false, max: 1 });
        try {
            let truncated: Promise<void> | undefined;
            await job.begin(async (tx) => {
                // Postgres aborts whichever side's deadlock check runs first,
                // and both start within a few milliseconds of each other, so
                // left alone the job can lose and the TRUNCATE is never retried.
                // This side waits ten times longer than the default second, so
                // the TRUNCATE's check is always the one that finds the cycle.
                await tx`set local deadlock_timeout = '10s'`;
                // The job holds the last table first …
                await tx.unsafe(`lock table ${last} in access share mode`);
                truncated = truncateAll();
                // … the TRUNCATE takes the rest and waits on it (each check is
                // a round trip to the server, until the wait shows up) …
                let waiting = 0;
                while (waiting === 0) {
                    const [row] = (await watch`
                        select count(*)::int as n from pg_locks l
                        join pg_stat_activity a on a.pid = l.pid
                        where not l.granted and a.query like 'truncate %'
                    `) as { n: number }[];
                    waiting = row!.n;
                }
                // … and the job then reads the first: a cycle. The TRUNCATE's
                // check comes nine seconds before the job's, so it is the one
                // that fails.
                await tx.unsafe(`lock table ${first} in access share mode`);
            });
            await truncated;
            const [left] = (await sql`
                select count(*)::int as n from public.households
            `) as { n: number }[];
            expect(left!.n).toBe(0);
        } finally {
            await job.close();
            await watch.close();
        }
    });
});

// On CI a database test that cannot run is a failure, not a skip: a PR whose
// api change selects these tests (check-changed) must have run them.
test("on CI a database describe that cannot run fails instead of skipping", () => {
    const was = process.env.CI;
    process.env.CI = "true";
    try {
        expect(() => describeDb(false, "no database here", () => {})).toThrow(
            "database tests cannot run here",
        );
    } finally {
        if (was === undefined) delete process.env.CI;
        else process.env.CI = was;
    }
});
