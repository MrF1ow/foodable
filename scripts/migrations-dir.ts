// The migrations directory a dry run or rehearsal reads: the checkout's own
// db/migrations, or the one --migrations-dir names. The flow proof
// (scripts/proofs/db-rehearse.ts) uses it to rehearse a pull request's
// migrations with main's scripts, so the pull request's code never runs.

import { resolve } from "node:path";

export function migrationsDir(argv: string[], root: string): string {
    const i = argv.indexOf("--migrations-dir");
    if (i === -1) return `${root}db/migrations`;
    const value = argv[i + 1];
    if (value === undefined || value.startsWith("--")) {
        throw new Error("--migrations-dir needs a value");
    }
    return resolve(value);
}
