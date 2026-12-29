// Prove that no household data was lost or changed.
//
//   bun run db:check-data --url <postgres url> > before.json
//   … the cutover, a restore, a rehearsal …
//   bun run db:check-data --url <postgres url> > after.json
//   diff before.json after.json        # empty: the data is the same
//
// `bun run` prints the command it runs, URL and password included, on stderr.
// For a real database pass `--url -` and the URL on stdin instead (or run it
// as `bun --silent run …`):
//
//   printf '%s' "$URL" | bun run db:check-data --url - > before.json
//
// For every household table (HOUSEHOLD_TABLES: what people entered or set),
// it prints the row count and an md5 over the table's rows ordered by primary
// key, as JSON with the tables in name order. Two runs on the same data print
// the same bytes, so a plain `diff` is the check, and a non-empty one names the
// tables that moved. Left out: the VOLATILE_COLUMNS (activity stamps such as
// users.last_seen_at, which a sign-in moves), the OPERATIONAL_TABLES (sessions, tokens,
// caches, counters, flags, generated notifications: they change through
// traffic and jobs, and none is household data) and recipe drafts with their
// rows (the draft sweep deletes them on its own). A table on neither list is
// reported, so a new table is checked until someone says otherwise, and
// db-check-data.test.ts fails until it is put on one of the two lists.
// A table a migration drops is simply absent from the report taken after it, so
// the diff of a before and an after names exactly the lines of the dropped tables
// and every table both databases still have must match.
//
// Take both snapshots with the writers stopped: nobody using the app, and no
// job that writes a household table running in between.
//
// It reads as the role the URL names, and refuses (exit 1) unless that role is
// a superuser or bypasses row level security: a role the policies bind, such
// as foodable_app (DATABASE_APP_URL), sees every household table as empty, and
// two empty snapshots would diff empty whatever changed. Use DATABASE_URL.
//
// It only reads: one read-only, repeatable-read transaction, so every table is
// read from the same snapshot even while the app runs. The session's own
// settings (time zone, date style, float digits) are pinned inside it, so a
// server or client configured differently prints the same report. The URL is
// never printed. The repo's .env is not read (the script runs with
// --no-env-file): the database is the one --url names.

import { SQL } from "bun";

/** Household data: what the household entered or set. A diff here is a loss. */
export const HOUSEHOLD_TABLES: readonly string[] = [
    "food_aliases",
    "food_barcodes",
    "foods",
    "fridge_items",
    "fridge_locations",
    "grocery_lines",
    "grocery_sections",
    "grocery_stores",
    "household_invites",
    "household_mcp_tokens",
    "household_members",
    "households",
    "meal_items",
    "meals",
    "member_allergens",
    "member_avatars",
    "member_dislikes",
    "member_score_settings",
    "notice_dismissals",
    "notification_prefs",
    "nutrition_goal_days",
    "nutrition_goals",
    "person_rules",
    "profiles",
    "recipe_favourites",
    "recipe_imports",
    "recipe_ingredients",
    "recipe_portions",
    "recipe_variant_overrides",
    "recipes",
    "share_links",
    "stock_movements",
    "store_rules",
    "users",
    "water_log",
    "weight_log",
];

/**
 * Not household data, and each changes through traffic or a job with nothing
 * lost: left out of the report.
 */
export const OPERATIONAL_TABLES: readonly string[] = [
    // Undo snapshots for agent actions, purged after a day.
    "agent_actions",
    // Sign-in throttling, swept.
    "auth_bans",
    "rate_limit_buckets",
    // Browser and agent sessions: a cutover signs people out and agents may
    // reconnect, which is accepted.
    "auth_codes",
    "oauth_login_sessions",
    "oauth_tokens",
    "refresh_tokens",
    "registered_clients",
    "site_sessions",
    // Recipe-link fetch memory and reader health, swept.
    "dead_links",
    "fetch_host_refusals",
    "social_reader_status",
    // Export links, swept after an hour.
    "export_archives",
    // Flag switches, pins and their counters.
    "feature_flag_values",
    "flag_assignments",
    "flag_beta_events",
    "flag_beta_members",
    "flag_eval_daily",
    "flag_snapshot",
    // Open Food Facts answers, a cache.
    "food_cache",
    // The product copy and its sync. A job fills them; they are not household data.
    "off_concepts",
    "off_import_seen",
    "off_products",
    "off_sync_state",
    // The key of each "Add to groceries" sheet sent, swept after 7 days.
    "grocery_add_keys",
    // Generated from the household's state, and swept after 30 days.
    "notifications",
    // Per-tool call counters.
    "tool_analytics",
];

/**
 * Columns of a household table that only record activity, left out of that
 * table's hash: a sign-in between the two snapshots stamps them, and nothing
 * the household entered or set changes. Every other column is hashed.
 */
export const VOLATILE_COLUMNS: Readonly<Record<string, readonly string[]>> = {
    // Stamped by any signed-in request when over an hour old
    // (apps/api/foodable_api/core/auth/viewer.py, _record_seen).
    users: ["last_seen_at"],
};

/** The refusal for a role row level security binds. */
export const RLS_BOUND =
    "db:check-data refuses this role: row level security binds it, so every household table would read as empty. Use a superuser or a role with BYPASSRLS (the service's DATABASE_URL, not DATABASE_APP_URL)";

export type TableCheck = { rows: number; md5: string };
export type Report = Record<string, TableCheck>;

const USAGE = "usage: bun run db:check-data --url <postgres url | ->";

export function parseArgs(argv: readonly string[]): { url: string } {
    let url: string | undefined;
    for (let i = 0; i < argv.length; i++) {
        const arg = argv[i]!;
        if (arg.startsWith("--url=")) {
            url = arg.slice("--url=".length);
            continue;
        }
        if (arg === "--url") {
            const value = argv[i + 1];
            if (value === undefined || value.startsWith("--")) {
                throw new Error(`--url needs a value\n${USAGE}`);
            }
            url = value;
            i++;
            continue;
        }
        // Never echo the argument: it may be a URL with a password in it.
        throw new Error(`unknown argument #${i + 1}\n${USAGE}`);
    }
    if (!url) throw new Error(`--url is required\n${USAGE}`);
    return { url };
}

/**
 * The URL `--url` names: as given, or, for `-`, the first line of stdin, so a
 * password never sits in an argument list or in `bun run`'s echo.
 */
export async function resolveUrl(
    url: string,
    stdin: () => Promise<string> = () => Bun.stdin.text(),
): Promise<string> {
    if (url !== "-") return url;
    const line = (await stdin()).split("\n")[0]!.trim();
    if (!line) throw new Error(`--url -: no URL on stdin\n${USAGE}`);
    return line;
}

/** The JSON a run prints: tables in name order, so two runs diff line by line. */
export function renderReport(report: Report): string {
    const sorted: Report = {};
    for (const name of Object.keys(report).sort()) {
        sorted[name] = { rows: report[name]!.rows, md5: report[name]!.md5 };
    }
    return `${JSON.stringify(sorted, null, 2)}\n`;
}

// Each table, with its primary key columns quoted and in key order. A table
// with no primary key is ordered by its whole row instead.
const TABLES_SQL = `
    select
        c.relname as name,
        quote_ident(n.nspname) || '.' || quote_ident(c.relname) as qualified,
        exists (
            select 1 from pg_attribute a
            where a.attrelid = c.oid and a.attname = 'recipe_id'
                and a.attnum > 0 and not a.attisdropped
        ) as has_recipe_id,
        coalesce(
            (
                select string_agg(quote_ident(a.attname), ', ' order by k.ord)
                from pg_index i
                cross join lateral unnest(i.indkey) with ordinality as k(attnum, ord)
                join pg_attribute a
                    on a.attrelid = i.indrelid and a.attnum = k.attnum
                where i.indrelid = c.oid and i.indisprimary
            ),
            ''
        ) as key_columns,
        array(
            select a.attname::text from pg_attribute a
            where a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped
            order by a.attnum
        ) as columns
    from pg_class c
    join pg_namespace n on n.oid = c.relnamespace
    where n.nspname = 'public' and c.relkind in ('r', 'p')
    order by c.relname collate "C"
`;

// A recipe draft: an imported recipe nobody has saved yet.
const DRAFT = `verification = 'unverified'`;

/** The rows of a table the check reads: all of them but a draft's. */
function householdRows(name: string, hasRecipeId: boolean): string {
    if (name === "recipes") return `where not (t.${DRAFT})`;
    if (hasRecipeId) {
        return `where not exists (select 1 from public.recipes r where r.id = t.recipe_id and r.${DRAFT})`;
    }
    return "";
}

/**
 * The text a row is hashed as: the whole row, or, for a table with
 * VOLATILE_COLUMNS, a row of every other column in table order (the same
 * spelling as the whole row's, less those fields).
 */
function rowText(name: string, columns: readonly string[]): string {
    const volatile = VOLATILE_COLUMNS[name];
    if (!volatile) return "t::text";
    const kept = columns
        .filter((c) => !volatile.includes(c))
        .map((c) => `t."${c.replaceAll('"', '""')}"`);
    return `row(${kept.join(", ")})::text`;
}

/**
 * Row count and md5 for every public table but OPERATIONAL_TABLES, drafts left
 * out, read in one read-only snapshot. `sql` may be a pool: one connection is
 * reserved for the whole read and given back afterwards.
 */
export async function checkData(sql: SQL): Promise<Report> {
    const conn = await sql.reserve();
    try {
        await conn.unsafe(
            "begin isolation level repeatable read, read only, deferrable",
        );
        try {
            // Only for this transaction: the caller's session keeps its own.
            await conn.unsafe(`
                set local timezone = 'UTC';
                set local datestyle = 'ISO, YMD';
                set local intervalstyle = 'postgres';
                set local extra_float_digits = 1;
                set local bytea_output = 'hex';
            `);
            const [who] = (await conn.unsafe(
                "select rolsuper or rolbypassrls as sees_all from pg_roles where rolname = current_user",
            )) as { sees_all: boolean }[];
            if (!who?.sees_all) throw new Error(RLS_BOUND);
            const tables = (await conn.unsafe(TABLES_SQL)) as {
                name: string;
                qualified: string;
                has_recipe_id: boolean;
                key_columns: string;
                columns: string[];
            }[];
            const report: Report = {};
            for (const t of tables) {
                if (OPERATIONAL_TABLES.includes(t.name)) continue;
                const text = rowText(t.name, t.columns);
                const order = t.key_columns || `${text} collate "C"`;
                const [row] = (await conn.unsafe(
                    `select count(*)::bigint::text as rows,
                            md5(coalesce(string_agg(${text}, E'\\n' order by ${order}), '')) as md5
                     from ${t.qualified} as t
                     ${householdRows(t.name, t.has_recipe_id)}`,
                )) as { rows: string; md5: string }[];
                report[t.name] = { rows: Number(row!.rows), md5: row!.md5 };
            }
            return report;
        } finally {
            await conn.unsafe("rollback");
        }
    } finally {
        conn.release();
    }
}

if (import.meta.main) {
    try {
        const url = await resolveUrl(parseArgs(process.argv.slice(2)).url);
        const sql = new SQL(url, { prepare: false, max: 1 });
        try {
            process.stdout.write(renderReport(await checkData(sql)));
        } finally {
            await sql.close();
        }
    } catch (err) {
        // A connection error can quote the URL: print only this script's own
        // usage errors whole, and of anything else only what kind it was.
        const own =
            err instanceof Error &&
            /^(--url|unknown argument|db:check-data refuses)/.test(err.message);
        const kind =
            (err as { code?: string } | null)?.code ??
            (err instanceof Error ? err.name : "error");
        console.error(
            own ? (err as Error).message : `db:check-data failed: ${kind}`,
        );
        process.exitCode = 1;
    }
}
