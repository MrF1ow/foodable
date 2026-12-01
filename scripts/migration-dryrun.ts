// Dry-run the pending migrations on a throwaway local Postgres.
//
//   bun run db:dryrun                         fixture mode (seed.sql + check.sql)
//   bun run db:dryrun --data prod-data.sql    real data from a data-only dump
//
// Every migration goes through the Python runner (`python -m
// foodable_api.migrate` in apps/api), so a dry run proves that runner and the
// files together. Until P19, Railway's pre-deploy runs the TS runner from the
// root image (no advisory lock); from P19 it runs the Python one from the api
// image. The runner loads db/bootstrap.sql (the roles, auth.users, auth.uid()
// and storage stubs the early migrations were written against) and applies
// every migration older than --pending-from as the baseline production already
// has. Then this loads data, and the runner applies the pending ones one
// transaction per file, in order, and stops at the first failure, as
// `bun run db:migrate` does. Nothing here connects to a remote database.
//
// Real data: take a data-only dump of the public schema with plain pg_dump,
//   pg_dump "$DATABASE_URL" --data-only --schema=public -f prod-data.sql
// It loads with session_replication_role = replica, so foreign keys into
// auth.users (not in the dump) are not checked. Pass --pending-from with the
// first migration that database has not applied.
//
// Needs initdb, pg_ctl and psql (set PG_BIN to their directory when they are
// not on PATH; pg_config --bindir is tried first), and uv with the api's
// dependencies (`uv sync --directory apps/api`).

import { mkdirSync, mkdtempSync, rmSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { startTempPostgres } from "../apps/server/src/db/testing/pg-temp.js";
import {
    findUv,
    runPythonMigrate,
    UV_HINT,
} from "../apps/server/src/db/testing/python-migrate.js";

// The fixture (seed.sql) is written against the schema before this version,
// and everything from here on, including future migrations, runs on top of it.
// Leave it alone; with --data, pass --pending-from to match the real database.
const DEFAULT_PENDING_FROM = "20261004230000";

// Pending migrations that claim to be safe to run twice; each is re-applied
// and the row counts compared.
const RERUNNABLE = [
    "20261005010100_food_catalog_backfill.sql",
    "20261005010200_fridge_locations_from_household.sql",
    "20261101120100_users_backfill.sql",
];

// The backfills above read columns the Phase 8 contract drops, so the re-run
// happens just before that migration, on the schema they were written for.
const RERUN_BEFORE = "20261031180000_phase8_contract.sql";

const ROOT = new URL("..", import.meta.url).pathname;
const MIGRATIONS = `${ROOT}db/migrations`;
const FIXTURES = `${ROOT}scripts/migration-dryrun`;
const PORT = process.env.PG_DRYRUN_PORT
    ? Number(process.env.PG_DRYRUN_PORT)
    : undefined;

function flag(name: string): string | undefined {
    const i = process.argv.indexOf(name);
    return i === -1 ? undefined : process.argv[i + 1];
}

const dataFile = flag("--data");
const pendingFrom = flag("--pending-from") ?? DEFAULT_PENDING_FROM;
const keep = process.argv.includes("--keep");

function fail(message: string): never {
    console.error(`\n${message}`);
    process.exitCode = 1;
    throw new Error("dry run failed");
}

function countsSql(includeUsers: boolean): string {
    const users = includeUsers
        ? "'users', (select count(*) from public.users),"
        : "";
    return `
    select json_build_object(
        'foods', (select count(*) from public.foods),
        'foods_with_calories', (select count(*) from public.foods where calories is not null),
        'food_barcodes', (select count(*) from public.food_barcodes),
        'fridge_locations', (select count(*) from public.fridge_locations),
        ${users}
        'null_food_id', (
            (select count(*) from public.fridge_items where food_id is null)
            + (select count(*) from public.grocery_lines where food_id is null)
            + (select count(*) from public.recipe_ingredients where food_id is null)
        )
    )`;
}

let pg: Awaited<ReturnType<typeof startTempPostgres>> | undefined;
let stage: string | undefined;

// The runner applies a folder. A folder of links to the first migrations is
// "the database as production has it": it records exactly those files, and a
// later run on the whole folder finds the rest pending. The links are the real
// files, so nothing here can edit a migration.
function folderOf(name: string, names: string[]): string {
    const dir = join(stage!, name);
    mkdirSync(dir);
    for (const file of names)
        symlinkSync(`${MIGRATIONS}/${file}`, join(dir, file));
    return dir;
}

/** Apply a folder with the Python runner; the files it applied, as `ok <label>` lines. */
async function runMigrations(
    pgUrl: string,
    dir: string,
    what: string,
): Promise<string[]> {
    const res = await runPythonMigrate(pgUrl, ["--dir", dir]);
    if (res.code !== 0) fail(`${what} failed:\n${res.stderr}${res.stdout}`);
    return res.stdout.split("\n").filter((line) => /^ok \d{14}_/.test(line));
}

try {
    if (!findUv()) fail(UV_HINT);
    stage = mkdtempSync(join(tmpdir(), "foodable-dryrun-"));
    pg = await startTempPostgres({ port: PORT });
    const { applyFile, psql, scalar, url } = pg;

    console.log(`postgres: ${await scalar("show server_version")}`);

    const files = [...new Bun.Glob("*.sql").scanSync(MIGRATIONS)].sort();
    const baseline = files.filter((f) => f < pendingFrom);
    const pending = files.filter((f) => f >= pendingFrom);
    if (pending.length === 0) fail(`no migrations at or after ${pendingFrom}`);

    // The runner loads db/bootstrap.sql itself, since the auth schema is missing.
    await runMigrations(url, folderOf("baseline", baseline), "the baseline");
    console.log(`baseline: ${baseline.length} migrations`);

    if (dataFile) {
        const res = await psql([
            "-1",
            "-c",
            "set session_replication_role = replica",
            "-f",
            dataFile,
        ]);
        if (!res.ok) fail(`loading ${dataFile} failed:\n${res.out}`);
        console.log(`data: ${dataFile}`);
    } else {
        const res = await applyFile(`${FIXTURES}/seed.sql`);
        if (!res.ok) fail(`seed.sql failed:\n${res.out}`);
        console.log("data: fixture seed.sql");
    }

    async function rerunCheck(
        applied: string[],
        label: string,
        includeUsers: boolean,
    ): Promise<void> {
        const files = RERUNNABLE.filter((f) => applied.includes(f));
        if (files.length === 0) return;
        const sql = countsSql(includeUsers);
        const before = await scalar(sql);
        for (const file of files) {
            const res = await applyFile(`${MIGRATIONS}/${file}`);
            if (!res.ok) fail(`re-running ${file} failed:\n${res.out}`);
        }
        const after = await scalar(sql);
        if (
            JSON.stringify(JSON.parse(after)) !==
            JSON.stringify(JSON.parse(before))
        ) {
            fail(
                `re-running changed counts:\n  before ${before}\n  after  ${after}`,
            );
        }
        console.log(`re-run (${label}): no-op`);
    }

    console.log(`pending: ${pending.length} migrations`);
    const applied: string[] = [];
    const report = (lines: string[]) => {
        for (const line of lines) {
            console.log(`  ok   ${line.slice("ok ".length)}.sql`);
        }
    };
    // The re-run check needs the schema as it stood just before the contract
    // migration, so the pending files go in two runs when the contract is among
    // them: everything before it, the check, then the rest.
    if (pending.includes(RERUN_BEFORE)) {
        const before = files.filter((f) => f < RERUN_BEFORE);
        report(
            await runMigrations(
                url,
                folderOf("before-contract", before),
                "the pending migrations before the Phase 8 contract",
            ),
        );
        applied.push(...pending.filter((f) => f < RERUN_BEFORE));
        await rerunCheck(applied, "pre-phase8", false);
    }
    report(
        await runMigrations(
            url,
            folderOf("all", files),
            "the pending migrations",
        ),
    );
    applied.push(...pending.filter((f) => !applied.includes(f)));

    const counts = JSON.parse(await scalar(countsSql(true)));
    console.log("result:", counts);
    if (counts.null_food_id !== 0) {
        fail(`${counts.null_food_id} item rows have no food_id`);
    }

    if (!dataFile) {
        const check = await applyFile(`${FIXTURES}/check.sql`);
        if (!check.ok) fail(`check.sql failed:\n${check.out}`);
        console.log("fixture expectations: ok");
    }

    await rerunCheck(
        applied.filter((f) => f >= RERUN_BEFORE),
        "post-pending",
        true,
    );
    console.log("\ndry run passed");
} catch (err) {
    if (process.exitCode !== 1) {
        console.error(err);
        process.exitCode = 1;
    }
} finally {
    await pg?.stop({ keep });
    if (stage) rmSync(stage, { recursive: true, force: true });
}
