// A migrated template database on the shared temp Postgres, and fresh copies
// of it: what the web's DB tests and these scripts' own tests start from.
import { SQL } from "bun";
import { migrate } from "./migrate.js";
import {
    createTestDatabase,
    ensureTemplate,
    type TempPostgres,
} from "./pg-temp.js";

// Long enough for the first caller in a process, which starts the shared
// server and migrates the template, on a busy machine.
export const DB_SETUP_TIMEOUT_MS = 120_000;

const MIGRATED_TEMPLATE = "foodable_migrated";

/** Build the migrated template on the shared server (once per process). */
export function prepareMigratedTemplate(): Promise<void> {
    return ensureTemplate(MIGRATED_TEMPLATE, async (url) => {
        const sql = new SQL(url, { prepare: false, max: 1 });
        try {
            await migrate(sql);
        } finally {
            await sql.close();
        }
    });
}

/** A fully migrated database of its own, copied from the template. */
export async function createMigratedDatabase(): Promise<TempPostgres> {
    await prepareMigratedTemplate();
    return createTestDatabase({ template: MIGRATED_TEMPLATE });
}
