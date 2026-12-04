// What a call changed in the database: a snapshot of every table before and
// after, diffed by primary key.
import { SQL } from "bun";

// Tables left out of every call's changed rows, each for a reason that holds.
// `tool_analytics` and `oauth_tokens` are NOT here: tools write both (the
// analytics row of the call itself, `delete_account` deleting a person's rows,
// the bearer check stamping `last_used_at`), so they are snapshotted below with
// their volatile or secret columns masked.
const EXCLUDED = [
    // The per-IP and per-key request counters: every call moves them and no tool reports it.
    "rate_limit_buckets",
    // Failed-login bans and their counters: login throttling state, not a tool's data.
    "auth_bans",
    // Short-lived sign-in handshakes of the login page: not written by any tool.
    "oauth_login_sessions",
    // The web's sign-in sessions (the api's since P15): the page recorder signs its
    // viewers in through them, and no tool writes them.
    "site_sessions",
    // The harness's own id counter (parity_ids), reset before each call.
    "parity_ids",
    // Flag evaluation telemetry and the cached flag snapshot: written by the evaluator on read, not by a tool.
    "flag_assignments",
    "flag_beta_events",
    "flag_beta_members",
    "flag_eval_daily",
    "flag_snapshot",
];

const SNAPSHOT_FN = `
create or replace function public.parity_snapshot() returns jsonb
language plpgsql as $fn$
declare
    r record;
    out jsonb := '{}'::jsonb;
    rows jsonb;
begin
    for r in
        select tablename from pg_tables
        where schemaname = 'public' and tablename <> all (array[${EXCLUDED.map((t) => `'${t}'`).join(",")}])
        order by tablename
    loop
        execute format(
            case r.tablename
              -- the ZIP is binary: kept as hex, which goldens.ts unpacks into its files
              when 'export_archives' then 'select coalesce(jsonb_agg((to_jsonb(t) - ''archive'') || jsonb_build_object(''archive_hex'', encode(t.archive, ''hex''))), ''[]'') from %I t'
              -- the picture is binary: only its sha256 and length are kept
              when 'member_avatars' then 'select coalesce(jsonb_agg((to_jsonb(t) - ''bytes'') || jsonb_build_object(''bytes_sha256'', encode(sha256(t.bytes), ''hex''), ''bytes_length'', octet_length(t.bytes))), ''[]'') from %I t'
              -- the real clock: when the call ran and how long it took
              when 'tool_analytics' then 'select coalesce(jsonb_agg(to_jsonb(t) - ''invoked_at'' - ''duration_ms''), ''[]'') from %I t'
              -- the token is a secret and the key: keep only a short hash of it
              when 'oauth_tokens' then 'select coalesce(jsonb_agg(to_jsonb(t) || jsonb_build_object(''token'', ''sha256:'' || left(encode(sha256(convert_to(t.token, ''UTF8'')), ''hex''), 16))), ''[]'') from %I t'
              -- stamped by the site middleware on a signed-in web request (src/last-seen.ts, at most hourly, throttled in memory): web activity, not a tool's effect
              when 'users' then 'select coalesce(jsonb_agg(to_jsonb(t) - ''last_seen_at''), ''[]'') from %I t'
              else 'select coalesce(jsonb_agg(to_jsonb(t)), ''[]'') from %I t'
            end, r.tablename) into rows;
        out := out || jsonb_build_object(r.tablename, rows);
    end loop;
    return out;
end $fn$;
`;

export type Row = Record<string, unknown>;
export type TableSnapshot = Map<string, Row>;
export type Snapshot = Map<string, TableSnapshot>;

export type TableDiff = {
    inserted?: Row[];
    updated?: { key: string; changes: Record<string, [unknown, unknown]> }[];
    deleted?: Row[];
};

export type Snapshotter = {
    snapshot(): Promise<Snapshot>;
    close(): Promise<void>;
};

/**
 * A tool's analytics row is written fire and forget, after the handler has
 * returned. Wait until no other connection is running a statement, twice in a
 * row, so that row is in the snapshot of the call that wrote it and not the next.
 */
async function settle(sql: SQL): Promise<void> {
    let quiet = 0;
    for (let i = 0; i < 1000 && quiet < 2; i++) {
        const [busy] = (await sql`
            select count(*)::int as n from pg_stat_activity
            where datname = current_database()
              and backend_type = 'client backend'
              and pid <> pg_backend_pid()
              and state <> 'idle'
        `) as { n: number }[];
        quiet = busy!.n === 0 ? quiet + 1 : 0;
        await Bun.sleep(5);
    }
}

export async function openSnapshotter(ownerUrl: string): Promise<Snapshotter> {
    const sql = new SQL(ownerUrl, { prepare: false, max: 1 });
    await sql.unsafe(SNAPSHOT_FN).simple();
    const pkRows = (await sql`
        select c.relname as tbl,
               (select array_agg(a.attname order by k.ord)
                from unnest(i.indkey) with ordinality as k(attnum, ord)
                join pg_attribute a on a.attrelid = c.oid and a.attnum = k.attnum) as cols
        from pg_index i
        join pg_class c on c.oid = i.indrelid
        join pg_namespace n on n.oid = c.relnamespace
        where n.nspname = 'public' and i.indisprimary
    `) as { tbl: string; cols: string[] }[];
    const pks = new Map(pkRows.map((r) => [r.tbl, r.cols]));
    return {
        async snapshot() {
            await settle(sql);
            const [row] =
                (await sql`select public.parity_snapshot() as snap`) as {
                    snap: Record<string, Row[]> | string;
                }[];
            const snap =
                typeof row!.snap === "string"
                    ? (JSON.parse(row!.snap) as Record<string, Row[]>)
                    : row!.snap;
            const out: Snapshot = new Map();
            for (const [tbl, rows] of Object.entries(snap)) {
                const cols = pks.get(tbl);
                const table: TableSnapshot = new Map();
                rows.forEach((r, i) => {
                    // A table with no primary key is keyed by its whole row.
                    const key = cols
                        ? cols.map((c) => String(r[c])).join("|")
                        : `${i}:${JSON.stringify(r)}`;
                    table.set(key, r);
                });
                out.set(tbl, table);
            }
            return out;
        },
        close: () => sql.close(),
    };
}

/** Tables are named in a fixed order; rows are sorted later by content. */
export function diffSnapshots(
    before: Snapshot,
    after: Snapshot,
): Record<string, TableDiff> {
    const out: Record<string, TableDiff> = {};
    for (const [tbl, rows] of [...after.entries()].sort((a, b) =>
        a[0].localeCompare(b[0]),
    )) {
        const prev = before.get(tbl) ?? new Map<string, Row>();
        const diff: TableDiff = {};
        for (const [key, row] of rows) {
            const old = prev.get(key);
            if (!old) {
                (diff.inserted ??= []).push(row);
                continue;
            }
            const changes: Record<string, [unknown, unknown]> = {};
            for (const col of new Set([
                ...Object.keys(old),
                ...Object.keys(row),
            ])) {
                if (JSON.stringify(old[col]) !== JSON.stringify(row[col])) {
                    changes[col] = [old[col], row[col]];
                }
            }
            if (Object.keys(changes).length) {
                (diff.updated ??= []).push({ key, changes });
            }
        }
        for (const [key, row] of prev) {
            if (!rows.has(key)) (diff.deleted ??= []).push(row);
        }
        if (diff.inserted || diff.updated || diff.deleted) out[tbl] = diff;
    }
    return out;
}
