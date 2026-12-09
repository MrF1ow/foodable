// Rehearse the pending migrations on a copy of production's data.
//
//   bun run db:rehearse                       dump production, dry-run what it has not applied
//   bun run db:rehearse --list                only say what is pending; no dump
//   bun run db:rehearse --key ~/.ssh/other    ssh identity for `railway ssh`
//   bun run db:rehearse --from-url <url>      read a database this machine reaches instead
//   printf '%s' "$URL" | bun run db:rehearse --from-url -   the same, URL on stdin
//
// Production Postgres is internal-only, so by default everything goes through
// `railway ssh` into the Postgres service container, which has psql and
// pg_dump. With --from-url the same two commands run here instead, with the
// local psql and pg_dump, on the database the URL names (any host: a tunnel to
// production, a restored copy, another platform's Postgres). The connection
// reaches them as libpq variables (PGHOST, PGUSER, PGPASSWORD, …) read from the
// URL, never as an argument, so `ps` and /proc show no password; this script
// never prints it either (`bun run` echoes its own arguments: pass `-` and the
// URL on stdin to keep it out of the echo). Two read-only calls: the applied
// versions from foodable_migrations.schema_migrations, then a data-only dump of
// the public schema. The dump is the household's real data. It is streamed into a fresh
// private directory outside the repo (0700, file 0600), and so is the
// throwaway cluster `db:dryrun` builds from it (FOODABLE_PG_TEST_DIR points
// there). The directory is removed when the run ends: on success, failure,
// Ctrl-C or kill.
//
// The dry run applies the pending files with the Python runner
// (`python -m foodable_api.migrate`, through uv), so a rehearsal proves that
// runner and the files together: the one the api image runs as its pre-deploy.

import { closeSync, mkdtempSync, openSync, rmSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { join, relative, resolve } from "node:path";
import { binPrefix, findPgBin, PG_BIN_HINT } from "./lib/pg/pg-shared.js";
import { stopClusterSync } from "./lib/pg/pg-temp.js";
import { findUv, UV_HINT } from "./lib/pg/python-migrate.js";
import { resolveUrl } from "./db-check-data.ts";

export const DEFAULTS = {
    project: "5c73bffd-c005-4e7f-8c92-57db06aed483",
    service: "Postgres",
    environment: "production",
    key: "~/.ssh/id_github_personal",
} as const;

export const APPLIED_SQL =
    "select version from foodable_migrations.schema_migrations order by version";

// Runs inside the Postgres container, where DATABASE_URL is its own URL.
export const APPLIED_COMMAND = `psql "$DATABASE_URL" -XAtq -v ON_ERROR_STOP=1 -c '${APPLIED_SQL}'`;
export const DUMP_COMMAND =
    'pg_dump "$DATABASE_URL" --data-only --schema=public --no-owner --no-privileges';

/**
 * One read-only call on the source: the shell line run in the Postgres
 * container over `railway ssh`, and the same call run here (--from-url), which
 * names no connection: libpq reads it from the PG* variables.
 */
export type SourceCommand = { remote: string; local: readonly string[] };

export const APPLIED: SourceCommand = {
    remote: APPLIED_COMMAND,
    local: ["psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-c", APPLIED_SQL],
};
export const DUMP: SourceCommand = {
    remote: DUMP_COMMAND,
    local: [
        "pg_dump",
        "--data-only",
        "--schema=public",
        "--no-owner",
        "--no-privileges",
    ],
};

// A URL's query parameters that libpq also reads from the environment.
const LIBPQ_PARAMS: Readonly<Record<string, string>> = {
    host: "PGHOST",
    port: "PGPORT",
    user: "PGUSER",
    password: "PGPASSWORD",
    dbname: "PGDATABASE",
    sslmode: "PGSSLMODE",
    sslrootcert: "PGSSLROOTCERT",
    sslcert: "PGSSLCERT",
    sslkey: "PGSSLKEY",
    sslcrl: "PGSSLCRL",
    sslnegotiation: "PGSSLNEGOTIATION",
    channel_binding: "PGCHANNELBINDING",
    gssencmode: "PGGSSENCMODE",
    connect_timeout: "PGCONNECT_TIMEOUT",
    application_name: "PGAPPNAME",
    options: "PGOPTIONS",
    target_session_attrs: "PGTARGETSESSIONATTRS",
};

/**
 * A postgres:// URL as the libpq variables that say the same thing. A query
 * parameter libpq has no variable for is refused rather than dropped, and no
 * error quotes the URL.
 */
export function libpqEnv(url: string): Record<string, string> {
    let parsed: URL;
    try {
        parsed = new URL(url);
    } catch {
        throw new Error("--from-url is not a URL");
    }
    if (parsed.protocol !== "postgres:" && parsed.protocol !== "postgresql:") {
        throw new Error("--from-url must be a postgres:// URL");
    }
    const env: Record<string, string> = {};
    const host = parsed.hostname.replace(/^\[(.*)\]$/, "$1");
    if (host) env.PGHOST = decodeURIComponent(host);
    if (parsed.port) env.PGPORT = parsed.port;
    if (parsed.username) env.PGUSER = decodeURIComponent(parsed.username);
    if (parsed.password) env.PGPASSWORD = decodeURIComponent(parsed.password);
    const database = decodeURIComponent(parsed.pathname.replace(/^\//, ""));
    if (database) env.PGDATABASE = database;
    for (const [name, value] of parsed.searchParams) {
        const variable = LIBPQ_PARAMS[name];
        if (!variable) {
            throw new Error(
                `--from-url: the query parameter ${JSON.stringify(name)} has no libpq variable`,
            );
        }
        env[variable] = value;
    }
    return env;
}

export type Options = {
    project: string;
    service: string;
    environment: string;
    key: string;
    list: boolean;
    /** Read this database with the local psql and pg_dump, not `railway ssh`. */
    fromUrl: string | null;
};

const USAGE = `usage: bun run db:rehearse [--list] [--key <path>]
                           [--project <id>] [--service <name>] [--environment <name>]
       bun run db:rehearse [--list] --from-url <postgres url | ->`;

const SSH_FLAGS: Readonly<
    Record<string, "key" | "project" | "service" | "environment">
> = {
    "--key": "key",
    "--project": "project",
    "--service": "service",
    "--environment": "environment",
};

export function parseArgs(argv: string[]): Options {
    const opts: Options = { ...DEFAULTS, list: false, fromUrl: null };
    const sshFlags: string[] = [];
    for (let i = 0; i < argv.length; i++) {
        const arg = argv[i]!;
        if (arg === "--list") {
            opts.list = true;
            continue;
        }
        if (arg.startsWith("--from-url=")) {
            opts.fromUrl = arg.slice("--from-url=".length);
            continue;
        }
        const name = arg === "--from-url" ? "fromUrl" : SSH_FLAGS[arg];
        const value = argv[i + 1];
        // Never echo an argument that is not a flag: it may be a URL with a
        // password in it.
        if (!name) {
            throw new Error(
                `unknown argument ${arg.startsWith("--") ? arg : `#${i + 1}`}\n${USAGE}`,
            );
        }
        if (value === undefined || value.startsWith("--")) {
            throw new Error(`${arg} needs a value\n${USAGE}`);
        }
        if (name !== "fromUrl") sshFlags.push(arg);
        (opts as Record<string, unknown>)[name] = value;
        i++;
    }
    if (opts.fromUrl !== null && sshFlags.length > 0) {
        throw new Error(
            `--from-url reads the database directly; ${sshFlags.join(", ")} only apply to railway ssh\n${USAGE}`,
        );
    }
    if (opts.fromUrl === "")
        throw new Error(`--from-url needs a value\n${USAGE}`);
    return opts;
}

export function expandHome(path: string, home: string): string {
    return path === "~" || path.startsWith("~/")
        ? join(home, path.slice(1))
        : path;
}

export function sshArgs(opts: Options, remote: string, home: string): string[] {
    return [
        "railway",
        "ssh",
        "-p",
        opts.project,
        "-s",
        opts.service,
        "-e",
        opts.environment,
        "-i",
        expandHome(opts.key, home),
        "--",
        remote,
    ];
}

/** What the local psql and pg_dump need from this shell; nothing else goes through. */
const LOCAL_ENV_NAMES = ["HOME", "USER", "LANG", "LC_ALL", "TMPDIR"] as const;

/**
 * How to run one of the two read-only commands against the source: inside
 * the Postgres container over `railway ssh` (the default), or here with the
 * local binaries in `pgBinDir` on the database --from-url names. Locally the
 * command sees only the connection (as libpq's PG* variables, so no argument
 * carries the password), PATH and the locale: never the repo's .env, a
 * shell's own DATABASE_URL or PG* settings, which would quietly point it
 * somewhere else.
 */
export function sourceSpawn(
    opts: Options,
    command: SourceCommand,
    home: string,
    base: Record<string, string | undefined>,
    pgBinDir: string,
): { argv: string[]; env: Record<string, string | undefined> } {
    if (opts.fromUrl === null) {
        return { argv: sshArgs(opts, command.remote, home), env: base };
    }
    const env: Record<string, string | undefined> = {
        PATH: base.PATH ? `${pgBinDir}:${base.PATH}` : pgBinDir,
    };
    for (const name of LOCAL_ENV_NAMES) {
        if (base[name] !== undefined) env[name] = base[name];
    }
    Object.assign(env, libpqEnv(opts.fromUrl));
    const [bin, ...args] = command.local;
    return { argv: [join(pgBinDir, bin!), ...args], env };
}

/** What the messages call the database read: production over ssh, else the source. */
export function sourceName(opts: Options): string {
    return opts.fromUrl === null ? "production" : "the source";
}

/** Migration versions from file names, in order. */
export function localVersions(files: string[]): string[] {
    return files
        .map((f) => /^(\d{14})_.+\.sql$/.exec(f)?.[1])
        .filter((v): v is string => v !== undefined)
        .sort();
}

/**
 * The versions psql printed, one per line. Anything else on the stream (a
 * CLI notice, a blank line) is ignored; the caller checks the result is not
 * empty, since production always has history.
 */
export function parseAppliedVersions(stdout: string): string[] {
    return stdout
        .split("\n")
        .map((l) => l.trim())
        .filter((l) => /^\d{14}$/.test(l))
        .sort();
}

export type Plan =
    | { kind: "up-to-date"; applied: number }
    | { kind: "pending"; pendingFrom: string; pending: string[] };

/**
 * What production has not applied. `db:dryrun --pending-from` treats every
 * file before the version as already applied and every one from it as
 * pending, so the pending set must be a suffix of the local files. A branch
 * behind production, or a new migration numbered before one production has,
 * cannot be rehearsed honestly, so both fail with what to do.
 */
export function planRehearsal(
    local: string[],
    applied: string[],
    source = "production",
): Plan {
    const onDisk = new Set(local);
    const missing = applied.filter((v) => !onDisk.has(v));
    if (missing.length > 0) {
        throw new Error(
            `${source} has applied ${missing.join(", ")}, which this checkout does not have; rebase on origin/main`,
        );
    }
    const done = new Set(applied);
    const pending = local.filter((v) => !done.has(v));
    if (pending.length === 0) {
        return { kind: "up-to-date", applied: applied.length };
    }
    const latest = applied.at(-1);
    const early = latest ? pending.filter((v) => v < latest) : [];
    if (early.length > 0) {
        throw new Error(
            `pending ${early.join(", ")} sorts before ${latest}, which ${source} already has; renumber it later than every applied migration`,
        );
    }
    return { kind: "pending", pendingFrom: pending[0]!, pending };
}

/**
 * A complete plain-format pg_dump, not a truncated stream or an error page.
 * pg_dump writes the "complete" line last (newer versions follow it with an
 * \unrestrict line), so a stream cut short never has it.
 */
export function looksLikeDump(text: string): boolean {
    return (
        text.includes("-- PostgreSQL database dump\n") &&
        text.includes("-- PostgreSQL database dump complete\n")
    );
}

/** The private directory must not sit inside the repo, where git could see it. */
export function isInside(dir: string, root: string): boolean {
    const rel = relative(resolve(root), resolve(dir));
    return rel === "" || (!rel.startsWith("..") && !rel.startsWith("/"));
}

// ---------------------------------------------------------------- adapters

const ROOT = new URL("..", import.meta.url).pathname;

async function main(): Promise<number> {
    const opts = parseArgs(process.argv.slice(2));
    if (opts.fromUrl !== null) opts.fromUrl = await resolveUrl(opts.fromUrl);
    const home = homedir();
    const source = sourceName(opts);

    const files = [...new Bun.Glob("*.sql").scanSync(`${ROOT}db/migrations`)];
    const local = localVersions(files);

    // Locally (--from-url) psql and pg_dump come from here; over railway ssh
    // the container has its own, and only the dry run needs ours.
    const pgDir = await findPgBin();
    if (!pgDir && opts.fromUrl !== null) {
        console.error(PG_BIN_HINT);
        return 1;
    }
    const spawnFor = (command: SourceCommand) =>
        sourceSpawn(opts, command, home, process.env, pgDir ?? "");

    console.log(
        opts.fromUrl === null
            ? `production: ${opts.project} / ${opts.environment} / ${opts.service}`
            : "source: the database --from-url names",
    );
    const appliedCall = spawnFor(APPLIED);
    const appliedRun = Bun.spawnSync(appliedCall.argv, {
        env: appliedCall.env,
        stdout: "pipe",
        stderr: "pipe",
    });
    const applied = parseAppliedVersions(appliedRun.stdout.toString());
    if (appliedRun.exitCode !== 0 || applied.length === 0) {
        console.error(
            `reading ${source}'s migration history failed (exit ${appliedRun.exitCode}):\n${appliedRun.stderr.toString().trim()}`,
        );
        return 1;
    }

    // There is no --pending-from override on purpose: the dump has
    // production's current schema, so it only loads into a baseline that
    // stops exactly where production does.
    const plan = planRehearsal(local, applied, source);
    if (plan.kind === "up-to-date") {
        console.log(
            `nothing pending: ${source} has applied all ${plan.applied} migrations in this checkout (latest ${applied.at(-1)})`,
        );
        return 0;
    }
    const { pendingFrom } = plan;
    console.log(
        `pending on ${source}: ${plan.pending.length} (${plan.pending.join(", ")})`,
    );
    if (opts.list) return 0;

    if (!pgDir) {
        console.error(PG_BIN_HINT);
        return 1;
    }
    const pgBin = binPrefix(pgDir);
    // Before anything is dumped: the dry run cannot start without the runner.
    if (!findUv()) {
        console.error(UV_HINT);
        return 1;
    }

    process.umask(0o077);
    const dir = mkdtempSync(join(tmpdir(), "foodable-rehearse-"));
    if (isInside(dir, ROOT)) {
        rmSync(dir, { recursive: true, force: true });
        console.error(`refusing to dump into ${dir}: it is inside the repo`);
        return 1;
    }
    const dumpPath = join(dir, "prod-data.sql");

    let child: ReturnType<typeof Bun.spawn> | undefined;
    let interrupted = false;
    let cleaned = false;
    const cleanup = () => {
        if (cleaned) return;
        cleaned = true;
        // The dry run's own cluster lives in here too (FOODABLE_PG_TEST_DIR):
        // stop it before removing its files, in case the run was killed
        // mid-way.
        for (const entry of new Bun.Glob("*/data/postmaster.pid").scanSync({
            cwd: dir,
            onlyFiles: true,
        })) {
            const data = join(dir, entry, "..");
            // Only when postmaster.pid still names this cluster's server.
            stopClusterSync(pgBin, data);
        }
        rmSync(dir, { recursive: true, force: true });
    };
    const onSignal = (signal: NodeJS.Signals) => {
        interrupted = true;
        child?.kill(signal);
    };
    process.on("SIGINT", onSignal);
    process.on("SIGTERM", onSignal);
    process.on("SIGHUP", onSignal);
    process.on("exit", cleanup);

    try {
        console.log(`dumping the source's public data into a private temp dir`);
        const fd = openSync(dumpPath, "wx", 0o600);
        try {
            const dumpCall = spawnFor(DUMP);
            child = Bun.spawn(dumpCall.argv, {
                env: dumpCall.env,
                stdout: fd,
                stderr: "pipe",
            });
            const code = await child.exited;
            const stderr = await new Response(
                child.stderr as ReadableStream,
            ).text();
            if (interrupted) return 130;
            if (code !== 0) {
                console.error(
                    `pg_dump failed (exit ${code}):\n${stderr.trim()}`,
                );
                return 1;
            }
        } finally {
            closeSync(fd);
        }
        const dump = Bun.file(dumpPath);
        if (!looksLikeDump(await dump.text())) {
            console.error(
                "the dump is incomplete (no end marker); not loading it",
            );
            return 1;
        }
        console.log(`dump: ${(dump.size / 1024).toFixed(0)} KiB\n`);

        child = Bun.spawn(
            [
                process.execPath,
                "run",
                `${ROOT}scripts/migration-dryrun.ts`,
                "--data",
                dumpPath,
                "--pending-from",
                pendingFrom,
            ],
            {
                stdio: ["ignore", "inherit", "inherit"],
                env: {
                    ...process.env,
                    TMPDIR: dir,
                    FOODABLE_PG_TEST_DIR: dir,
                },
            },
        );
        const code = await child.exited;
        if (interrupted) return 130;
        return code;
    } finally {
        child = undefined;
        cleanup();
        console.log("\ndump and throwaway cluster removed");
    }
}

if (import.meta.main) {
    const help = process.argv
        .slice(2)
        .some((a) => a === "--help" || a === "-h");
    if (help) {
        console.log(USAGE);
        process.exit(0);
    }
    try {
        process.exitCode = await main();
    } catch (err) {
        console.error(err instanceof Error ? err.message : err);
        process.exitCode = 1;
    }
}
