/**
 * `bun run foods:merge-duplicates [...]`: the api's operator commands
 * (`python -m foodable_api.cli <command>`), through uv, on the operator's own
 * DATABASE_URL (the shell's, or the repo's .env, which Bun loads from the
 * working directory). The child gets only what `migrateEnv` lets through, with
 * the shell's PG* settings, as `bun run db:migrate` does.
 */

import { API_DIR, UV_HINT, findUv, migrateEnv } from "./python-migrate.js";

export function cliArgv(uv: string, args: readonly string[]): string[] {
    return [
        uv,
        "run",
        "--frozen",
        "--directory",
        API_DIR,
        "python",
        "-m",
        "foodable_api.cli",
        ...args,
    ];
}

if (import.meta.main) {
    const uv = findUv();
    if (!uv) {
        console.error(UV_HINT);
        process.exit(1);
    }
    const url = process.env.DATABASE_URL?.trim() ?? "";
    const env = migrateEnv(url, process.env, { libpqEnv: true });
    // Unset stays unset: the command itself says so (and --help needs no database).
    if (!url) delete env.DATABASE_URL;
    const proc = Bun.spawn(cliArgv(uv, process.argv.slice(2)), {
        env,
        stdin: "ignore",
        stdout: "inherit",
        stderr: "inherit",
    });
    process.exit(await proc.exited);
}
