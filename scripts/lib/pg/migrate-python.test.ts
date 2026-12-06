import { mkdtempSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, join } from "node:path";
import { afterAll, describe, expect, test } from "bun:test";
import { SQL } from "bun";
import { listMigrationFiles, migrate } from "./migrate.js";
import { createMigratedDatabase } from "./migrated.js";
import { createTestDatabase, findPgBin } from "./pg-temp.js";
import { findUv, runPythonMigrate } from "./python-migrate.js";

// The Python runner (apps/api, `python -m foodable_api.migrate`) takes over from
// the Bun one in production (Q28). These tests are the proof it is a drop-in: the
// same files give the same ledger and the same schema, and each runner reads
// what the other wrote. The Bun runner (./migrate.ts) is still what the test
// databases are migrated with (./migrated.ts); since P19 production's pre-deploy
// runs the Python one from the api image.

const pgAvailable = await findPgBin();
const uvAvailable = findUv() !== null;
if (!pgAvailable || !uvAvailable) {
    const missing = !pgAvailable ? "initdb (set PG_BIN)" : "uv";
    if (process.env.CI) {
        throw new Error(`migrate-python tests need ${missing}`);
    }
    console.warn(`migrate-python tests skipped: no ${missing}`);
}

const tempDirs: string[] = [];
function tempDir(prefix: string): string {
    const dir = mkdtempSync(join(tmpdir(), prefix));
    tempDirs.push(dir);
    return dir;
}
afterAll(() => {
    for (const dir of tempDirs) rmSync(dir, { recursive: true, force: true });
});

type LedgerRow = { version: string; name: string; statements: string[] };

async function ledger(sql: SQL): Promise<LedgerRow[]> {
    return (await sql`
        select version, name, statements
        from foodable_migrations.schema_migrations
        order by version
    `) as LedgerRow[];
}

// What a person could tell apart: every column, index, policy, constraint,
// grant and function the migrations leave behind, in a fixed order.
const SCHEMA_FINGERPRINT = `
    select json_build_object(
        'columns', (select json_agg(c) from (
            select table_schema, table_name, column_name, ordinal_position,
                   data_type, is_nullable, column_default
            from information_schema.columns
            where table_schema not in ('pg_catalog', 'information_schema')
            order by 1, 2, 4
        ) c),
        'indexes', (select json_agg(i) from (
            select schemaname, tablename, indexname, indexdef
            from pg_indexes
            where schemaname not in ('pg_catalog', 'information_schema')
            order by 1, 2, 3
        ) i),
        'policies', (select json_agg(p) from (
            select schemaname, tablename, policyname, cmd, roles, qual, with_check
            from pg_policies order by 1, 2, 3
        ) p),
        'constraints', (select json_agg(k) from (
            select conrelid::regclass::text as rel, conname,
                   pg_get_constraintdef(oid) as def
            from pg_constraint
            where connamespace in (select oid from pg_namespace
                where nspname not in ('pg_catalog', 'information_schema'))
            order by 1, 2
        ) k),
        'grants', (select json_agg(g) from (
            select grantee, table_schema, table_name, privilege_type
            from information_schema.role_table_grants
            where table_schema not in ('pg_catalog', 'information_schema')
            order by 1, 2, 3, 4
        ) g),
        'functions', (select json_agg(f) from (
            select p.oid::regprocedure::text as signature,
                   pg_get_functiondef(p.oid) as def
            from pg_proc p
            join pg_namespace n on n.oid = p.pronamespace
            where n.nspname in ('public', 'auth', 'storage')
            order by 1
        ) f)
    )::text as fingerprint
`;

async function fingerprint(sql: SQL): Promise<unknown> {
    const [row] = (await sql.unsafe(SCHEMA_FINGERPRINT)) as {
        fingerprint: string;
    }[];
    return JSON.parse(row!.fingerprint);
}

(pgAvailable && uvAvailable ? describe : describe.skip)(
    "the Python runner",
    () => {
        test("writes the ledger rows the Bun runner writes, byte for byte", async () => {
            const files = listMigrationFiles();
            // The template behind createMigratedDatabase is built by the Bun runner.
            const bun = await createMigratedDatabase();
            const py = await createTestDatabase();
            const bunSql = new SQL(bun.url, { prepare: false, max: 1 });
            const pySql = new SQL(py.url, { prepare: false, max: 1 });
            try {
                const run = await runPythonMigrate(py.url);
                expect(run.stderr).toBe("");
                expect(run.code).toBe(0);

                const fromBun = await ledger(bunSql);
                const fromPython = await ledger(pySql);
                expect(fromPython.length).toBe(files.length);
                expect(fromPython).toEqual(fromBun);

                // And against the files themselves, not only against each other.
                for (const [i, file] of files.entries()) {
                    const text = await Bun.file(file.path).text();
                    const row = fromPython[i]!;
                    expect(row.version).toBe(file.version);
                    expect(row.name).toBe(file.name);
                    expect(row.statements).toEqual([text]);
                }
                const bytes = await pySql`
                    select version, octet_length(statements[1]) as bytes
                    from foodable_migrations.schema_migrations
                    order by version
                `;
                // The decoded text, as the ledger holds it: a BOM is not part of it.
                for (const [i, file] of files.entries()) {
                    expect(Number(bytes[i].bytes)).toBe(
                        Buffer.byteLength(
                            await Bun.file(file.path).text(),
                            "utf8",
                        ),
                    );
                }
            } finally {
                await bunSql.close();
                await pySql.close();
                await bun.stop();
                await py.stop();
            }
        });

        test("leaves the schema the Bun runner leaves", async () => {
            const bun = await createMigratedDatabase();
            const py = await createTestDatabase();
            const bunSql = new SQL(bun.url, { prepare: false, max: 1 });
            const pySql = new SQL(py.url, { prepare: false, max: 1 });
            try {
                const run = await runPythonMigrate(py.url);
                expect(run.code).toBe(0);
                const expected = await fingerprint(bunSql);
                expect(JSON.stringify(expected).length).toBeGreaterThan(10_000);
                expect(await fingerprint(pySql)).toEqual(expected);
            } finally {
                await bunSql.close();
                await pySql.close();
                await bun.stop();
                await py.stop();
            }
        });

        test("finds nothing pending on a database the Bun runner migrated, and changes nothing", async () => {
            // The stand-in for a copy of production's ledger: every file applied
            // by the runner production has used so far.
            const bun = await createMigratedDatabase();
            const sql = new SQL(bun.url, { prepare: false, max: 1 });
            try {
                const before = await ledger(sql);
                const files = listMigrationFiles();

                const list = await runPythonMigrate(bun.url, ["--list"]);
                expect(list.code).toBe(0);
                const lines = list.stdout.trim().split("\n");
                expect(lines).toEqual(
                    files.map((f) => `applied  ${f.version}_${f.name}`),
                );
                expect(lines.some((l) => l.startsWith("pending"))).toBe(false);

                const run = await runPythonMigrate(bun.url);
                expect(run.code).toBe(0);
                expect(run.stdout.trim()).toBe("nothing to apply");
                expect(await ledger(sql)).toEqual(before);
            } finally {
                await sql.close();
                await bun.stop();
            }
        });

        test("leaves a ledger the Bun runner still reads", async () => {
            const py = await createTestDatabase();
            const sql = new SQL(py.url, { prepare: false, max: 1 });
            try {
                expect((await runPythonMigrate(py.url)).code).toBe(0);
                const files = listMigrationFiles();
                const seen = await migrate(sql, { dryRun: true });
                expect(seen.pending).toEqual([]);
                expect(seen.applied).toEqual(
                    files.map((f) => `${f.version}_${f.name}`),
                );
                expect((await migrate(sql, { log: () => {} })).applied).toEqual(
                    [],
                );
            } finally {
                await sql.close();
                await py.stop();
            }
        });

        test("rolls back by deleting the two ledger rows: the old runner stops refusing, a re-run re-applies", async () => {
            // Q25: the cutover adds two idempotent migrations. The old image's
            // pre-deploy refuses a ledger with versions it has no file for, so a
            // rollback drops those rows; a later cutover applies the files again.
            const bun = await createMigratedDatabase();
            const sql = new SQL(bun.url, { prepare: false, max: 1 });
            try {
                const dir = tempDir("foodable-mig-q25-");
                // Links, not copies: the real files, which no test can edit.
                for (const file of listMigrationFiles()) {
                    symlinkSync(file.path, join(dir, basename(file.path)));
                }
                const one = "29990101000000_create_rollback_probe_a";
                const two = "29990101000100_create_rollback_probe_b";
                writeFileSync(
                    join(dir, `${one}.sql`),
                    `create table if not exists public.rollback_probe_a (id int primary key);
alter table public.rollback_probe_a enable row level security;
grant select, insert, update, delete on public.rollback_probe_a to service_role;`,
                );
                writeFileSync(
                    join(dir, `${two}.sql`),
                    `create table if not exists public.rollback_probe_b (id int primary key);
alter table public.rollback_probe_b enable row level security;
grant select, insert, update, delete on public.rollback_probe_b to service_role;`,
                );

                const cutover = await runPythonMigrate(bun.url, ["--dir", dir]);
                expect(cutover.code).toBe(0);
                expect(cutover.stdout.trim().split("\n")).toEqual([
                    `ok ${one}`,
                    `ok ${two}`,
                ]);

                // The old runner, reading db/migrations as it was on main.
                await expect(migrate(sql, { dryRun: true })).rejects.toThrow(
                    "Migration history diverged: recorded version 29990101000000 has no file on disk",
                );

                await sql`
                    delete from foodable_migrations.schema_migrations
                    where version in ('29990101000000', '29990101000100')
                `;
                const old = await migrate(sql, { dryRun: true });
                expect(old.pending).toEqual([]);

                // Re-cutover: both files apply again, harmlessly.
                const again = await runPythonMigrate(bun.url, ["--dir", dir]);
                expect(again.code).toBe(0);
                expect(again.stdout.trim().split("\n")).toEqual([
                    `ok ${one}`,
                    `ok ${two}`,
                ]);
                const rows = await ledger(sql);
                expect(rows.slice(-2).map((r) => r.version)).toEqual([
                    "29990101000000",
                    "29990101000100",
                ]);
            } finally {
                await sql.close();
                await bun.stop();
            }
        });

        test("applies a file with a leading BOM and records it without the BOM, as the Bun runner does", async () => {
            // An editor can save a migration with a UTF-8 BOM. Bun.file().text()
            // drops it; Postgres would reject U+FEFF as the first character.
            const dir = tempDir("foodable-mig-bom-");
            const name = "29990101000000_create_bom_probe";
            writeFileSync(
                join(dir, `${name}.sql`),
                Buffer.concat([
                    Buffer.from([0xef, 0xbb, 0xbf]),
                    Buffer.from(
                        "create table if not exists public.bom_probe (id int primary key);\r\n",
                    ),
                ]),
            );
            const bun = await createTestDatabase();
            const py = await createTestDatabase();
            const bunSql = new SQL(bun.url, { prepare: false, max: 1 });
            const pySql = new SQL(py.url, { prepare: false, max: 1 });
            try {
                await migrate(bunSql, { dir, log: () => {} });
                const run = await runPythonMigrate(py.url, ["--dir", dir]);
                expect(run.stderr).toBe("");
                expect(run.code).toBe(0);
                // On an empty database the runner loads the bootstrap first.
                expect(run.stdout.trim().split("\n")).toEqual([
                    "ok bootstrap",
                    `ok ${name}`,
                ]);

                const fromBun = await ledger(bunSql);
                const fromPython = await ledger(pySql);
                expect(fromPython).toEqual(fromBun);
                expect(fromPython[0]!.statements).toEqual([
                    "create table if not exists public.bom_probe (id int primary key);\r\n",
                ]);
            } finally {
                await bunSql.close();
                await pySql.close();
                await bun.stop();
                await py.stop();
            }
        });

        test("refuses a ledger with a version that has no file, as the Bun runner does", async () => {
            const bun = await createMigratedDatabase();
            const sql = new SQL(bun.url, { prepare: false, max: 1 });
            try {
                await sql`
                    insert into foodable_migrations.schema_migrations (version, name, statements)
                    values ('20990101120000', 'ghost', array['select 1'])
                `;
                const message =
                    "Migration history diverged: recorded version 20990101120000 has no file on disk";
                await expect(migrate(sql, { dryRun: true })).rejects.toThrow(
                    message,
                );
                for (const args of [[], ["--list"]]) {
                    const run = await runPythonMigrate(bun.url, args);
                    expect(run.code).toBe(1);
                    expect(run.stderr.trim()).toBe(`error: ${message}`);
                    expect(run.stdout).toBe("");
                }
            } finally {
                await sql.close();
                await bun.stop();
            }
        });

        test("bun run db:migrate honours the shell's libpq settings, as the Bun runner did", async () => {
            const bun = await createMigratedDatabase();
            try {
                // A URL with no database name: libpq takes it from PGDATABASE.
                const url = new URL(bun.url);
                const database = url.pathname.slice(1);
                url.pathname = "";
                const wrapper = new URL("./python-migrate.ts", import.meta.url)
                    .pathname;
                const proc = Bun.spawn(
                    [process.execPath, "--no-env-file", wrapper, "--list"],
                    {
                        env: {
                            ...process.env,
                            DATABASE_URL: url.toString(),
                            PGDATABASE: database,
                        },
                        stdout: "pipe",
                        stderr: "pipe",
                    },
                );
                const [stdout, stderr, code] = await Promise.all([
                    new Response(proc.stdout).text(),
                    new Response(proc.stderr).text(),
                    proc.exited,
                ]);
                expect(stderr).toBe("");
                expect(code).toBe(0);
                const lines = stdout.trim().split("\n");
                expect(lines.length).toBe(listMigrationFiles().length);
                expect(
                    lines.every((line) => line.startsWith("applied  ")),
                ).toBe(true);
            } finally {
                await bun.stop();
            }
        });
    },
);
