// A migrated test database per describe, for the web's tests that run the
// real api beside it (`real-api.ts`). It lives outside apps/web/src: the web
// itself opens no database (scripts/conventions/web-drain.test.ts), only its
// tests seed one, in plain SQL.
import { SQL } from "bun";
import { afterAll, beforeAll, describe } from "bun:test";
import {
    createMigratedDatabase,
    DB_SETUP_TIMEOUT_MS,
} from "../../../../scripts/lib/pg/migrated.js";
import {
    findPgBin,
    type TempPostgres,
} from "../../../../scripts/lib/pg/pg-temp.js";

export {
    createMigratedDatabase,
    DB_SETUP_TIMEOUT_MS,
    prepareMigratedTemplate,
} from "../../../../scripts/lib/pg/migrated.js";

export type DbCtx = {
    /** The owner (superuser) connection: seeding and assertions. */
    sql: SQL;
    pg: TempPostgres;
    /** Empties every public table, so each test starts from nothing. */
    truncateAll(): Promise<void>;
};

/** Postgres's SQLSTATE for a transaction it failed to break a deadlock. */
const DEADLOCK_DETECTED = "40P01";
const TRUNCATE_ATTEMPTS = 5;

export async function setupTestDatabase(): Promise<DbCtx> {
    const pg = await createMigratedDatabase();
    const sql = new SQL(pg.url, { prepare: false, max: 1 });
    async function truncateAll(): Promise<void> {
        const rows = (await sql`
            select tablename from pg_tables where schemaname = 'public'
        `) as { tablename: string }[];
        if (rows.length === 0) return;
        const names = rows.map((r) => `"public"."${r.tablename}"`).join(", ");
        // The api this database serves runs its jobs on it too (`real-api.ts`):
        // a job holding one table while it reads another deadlocks with the
        // TRUNCATE of them all, and Postgres may fail the TRUNCATE. Only the
        // tests truncate, so the cycle is theirs; once the job is done the next
        // try goes through.
        for (let attempt = 1; ; attempt++) {
            try {
                await sql
                    .unsafe(`truncate ${names} restart identity cascade`)
                    .simple();
                return;
            } catch (err) {
                const deadlock =
                    (err as { errno?: unknown }).errno === DEADLOCK_DETECTED;
                if (!deadlock || attempt >= TRUNCATE_ATTEMPTS) throw err;
            }
        }
    }
    return { sql, pg, truncateAll };
}

/** Whether this machine can run the real api on a test database. */
export const realApiAvailable =
    (await findPgBin()) !== null && Bun.which("uv") !== null;

/**
 * A describe with a migrated database of its own (skipped when `enabled` is
 * false, e.g. no Postgres binaries or no uv on this machine). On CI it throws
 * instead: CI installs both, and a skip there would pass a PR whose checks
 * never ran.
 */
export function describeDb(
    enabled: boolean,
    name: string,
    fn: (ctx: () => DbCtx) => void,
): void {
    if (!enabled && process.env.CI) {
        throw new Error(
            `${name}: database tests cannot run here (CI needs initdb on PATH or PG_BIN, and uv)`,
        );
    }
    (enabled ? describe : describe.skip)(name, () => {
        let shared: DbCtx | undefined;
        beforeAll(async () => {
            shared = await setupTestDatabase();
        }, DB_SETUP_TIMEOUT_MS);
        afterAll(async () => {
            if (!shared) return;
            await shared.sql.close();
            await shared.pg.stop();
            shared = undefined;
        });
        fn(() => {
            if (!shared) throw new Error("database not initialized");
            return shared;
        });
    });
}
