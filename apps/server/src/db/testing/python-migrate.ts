/**
 * The way every script reaches the migration runner: the Python one in
 * apps/api (`python -m foodable_api.migrate`), through uv.
 *
 * `bun run db:migrate [--list]` is this file run as a program, so it reads
 * DATABASE_URL (the shell's, or the repo's .env, which Bun loads from the
 * working directory) exactly as the Bun runner it replaces did. `db:dev
 * migrate` and `db:dryrun` call `runPythonMigrate` with the throwaway or dev
 * database they own. `src/db/migrate.ts` is the TypeScript runner that stays
 * only to migrate the test databases, until the TS tests move (P18).
 */

import { join, resolve } from "node:path";

const REPO_ROOT = new URL("../../../../..", import.meta.url).pathname;

/** The api's uv project; `uv run --directory` makes it the working directory. */
export const API_DIR = join(REPO_ROOT, "apps/api");

export const UV_HINT =
    "uv not found. The migration runner is Python (apps/api): install uv from https://docs.astral.sh/uv/ and run `uv sync --directory apps/api`.";

export function findUv(): string | null {
    return Bun.which("uv");
}

/** The command line: locked to uv.lock, run from apps/api, extra args after. */
export function migrateArgv(uv: string, args: readonly string[]): string[] {
    return [
        uv,
        "run",
        "--frozen",
        "--directory",
        API_DIR,
        "python",
        "-m",
        "foodable_api.migrate",
        ...args,
    ];
}

/**
 * `--dir` names a folder where the caller is standing; uv runs the module from
 * apps/api, so make it absolute first.
 */
export function resolveDirArg(
    args: readonly string[],
    cwd: string = process.cwd(),
): string[] {
    return args.map((arg, i) => {
        if (arg.startsWith("--dir=")) {
            return `--dir=${resolve(cwd, arg.slice("--dir=".length))}`;
        }
        return args[i - 1] === "--dir" ? resolve(cwd, arg) : arg;
    });
}

/** What uv and Python need to run from a shell: where things are, and locale. */
const CHILD_ENV_NAMES: ReadonlySet<string> = new Set([
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "LANGUAGE",
    "TERM",
    "NO_COLOR",
    "TMPDIR",
    "TMP",
    "TEMP",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
]);
const CHILD_ENV_PREFIXES = ["UV_", "LC_"] as const;

/**
 * The child's whole environment. The runner reads only DATABASE_URL, and the
 * caller names which database that is, so a shell's DATABASE_URL never leaks
 * through to a throwaway run. Everything else is left out: the repo's `.env`
 * (Bun loads it into this process) holds secrets the runner has no use for, and
 * libpq's own PG* variables (PGSSLMODE, PGOPTIONS, ...) would quietly change how
 * a throwaway database is reached. Only what uv and Python strictly need goes
 * through: PATH, HOME, the locale and temp folders, uv's `UV_*` settings and the
 * certificate locations.
 *
 * `bun run db:migrate` (this file as a program) is the exception: it runs on
 * the operator's own DATABASE_URL, and the Bun runner it replaces honoured the
 * shell's libpq settings (a URL without its password plus PGPASSWORD, PGSSL*,
 * PGSERVICE), so `libpqEnv` passes the PG* variables through for it.
 */
export function migrateEnv(
    databaseUrl: string,
    base: Record<string, string | undefined> = process.env,
    opts: { libpqEnv?: boolean } = {},
): Record<string, string> {
    const env: Record<string, string> = {};
    for (const [key, value] of Object.entries(base)) {
        if (value === undefined) continue;
        if (
            CHILD_ENV_NAMES.has(key) ||
            CHILD_ENV_PREFIXES.some((prefix) => key.startsWith(prefix)) ||
            (opts.libpqEnv && key.startsWith("PG"))
        ) {
            env[key] = value;
        }
    }
    env.DATABASE_URL = databaseUrl;
    return env;
}

export type PythonMigrateResult = {
    code: number;
    stdout: string;
    stderr: string;
};

/**
 * Run the Python runner against `databaseUrl`. By default its output is
 * captured; `inherit` streams it to this process's terminal (stdout and
 * stderr come back empty). `libpqEnv` passes the shell's PG* variables
 * through (only for the operator's own database, see `migrateEnv`).
 */
export async function runPythonMigrate(
    databaseUrl: string,
    args: readonly string[] = [],
    opts: { inherit?: boolean; libpqEnv?: boolean } = {},
): Promise<PythonMigrateResult> {
    if (!databaseUrl) throw new Error("DATABASE_URL is not set");
    const uv = findUv();
    if (!uv) throw new Error(UV_HINT);
    const proc = Bun.spawn(migrateArgv(uv, resolveDirArg(args)), {
        env: migrateEnv(databaseUrl, process.env, {
            libpqEnv: opts.libpqEnv,
        }),
        stdin: "ignore",
        stdout: opts.inherit ? "inherit" : "pipe",
        stderr: opts.inherit ? "inherit" : "pipe",
    });
    const [stdout, stderr, code] = await Promise.all([
        opts.inherit ? "" : new Response(proc.stdout).text(),
        opts.inherit ? "" : new Response(proc.stderr).text(),
        proc.exited,
    ]);
    return { code, stdout, stderr };
}

if (import.meta.main) {
    const url = process.env.DATABASE_URL?.trim();
    if (!url) {
        console.error("DATABASE_URL is not set");
        process.exit(1);
    }
    try {
        const { code } = await runPythonMigrate(url, process.argv.slice(2), {
            inherit: true,
            libpqEnv: true,
        });
        process.exit(code);
    } catch (err) {
        console.error(err instanceof Error ? err.message : err);
        process.exit(1);
    }
}
