// The throwaway database a parity run records against: the real migrations,
// the clock shadows (scripts/parity/clock.sql) and the seed
// (scripts/parity/seed.sql), copied from a template for each recording so
// every era starts from the same rows.
import { SQL } from "bun";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { migrate } from "../../../../scripts/lib/pg/migrate.js";
import {
    createTestDatabase,
    ensureTemplate,
    type TempPostgres,
} from "../../../../scripts/lib/pg/pg-temp.js";

const PARITY_DIR = join(
    import.meta.dir,
    "..",
    "..",
    "..",
    "..",
    "scripts",
    "parity",
);

export type ParityDatabase = {
    /** The owner connection URL (DATABASE_URL). */
    ownerUrl: string;
    /** The foodable_app URL (DATABASE_APP_URL): row level security applies. */
    appUrl: string;
    pg: TempPostgres;
    stop(): Promise<void>;
};

function sqlFile(name: string, instant: string): string {
    return readFileSync(join(PARITY_DIR, name), "utf8").replaceAll(
        "{{instant}}",
        () => instant,
    );
}

async function runFile(url: string, text: string): Promise<void> {
    const sql = new SQL(url, { prepare: false, max: 1 });
    try {
        await sql.unsafe(text).simple();
    } finally {
        await sql.close();
    }
}

/** Database-level settings are not copied from a template: apply them again. */
async function applySettings(url: string, instant: string): Promise<void> {
    const sql = new SQL(url, { prepare: false, max: 1 });
    try {
        await sql
            .unsafe(
                `do $$ begin
                   execute format('alter database %I set foodable.now = %L', current_database(), '${instant}');
                   execute format('alter database %I set search_path = public, pg_catalog', current_database());
                   execute format('alter database %I set timezone = %L', current_database(), 'UTC');
                 end $$;`,
            )
            .simple();
    } finally {
        await sql.close();
    }
}

/**
 * A fresh seeded database at `instant`. The first call in a process builds the
 * template (migrate, clock, seed); later calls copy it.
 */
export async function createParityDatabase(
    instant: string,
): Promise<ParityDatabase> {
    const template = `parity_${Bun.hash(instant).toString(36)}`;
    await ensureTemplate(template, async (url) => {
        const sql = new SQL(url, { prepare: false, max: 1 });
        try {
            await migrate(sql);
        } finally {
            await sql.close();
        }
        await runFile(url, sqlFile("clock.sql", instant));
        await runFile(url, sqlFile("seed.sql", instant));
    });
    const pg = await createTestDatabase({ template });
    await applySettings(pg.url, instant);
    // The test server trusts local connections, so foodable_app needs no password.
    const app = new URL(pg.url);
    app.username = "foodable_app";
    return {
        ownerUrl: pg.url,
        appUrl: app.toString(),
        pg,
        stop: () => pg.stop(),
    };
}
