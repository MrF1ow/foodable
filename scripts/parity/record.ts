// `bun run parity:record [--out <dir>] [--now <iso>]`
//
// Records every tool in both protocol eras, for five viewers, from today's
// TypeScript server on a throwaway Postgres. The recorder lives with the app
// (apps/server/tests/parity/record.ts: it imports the app and the MCP client,
// which resolve from the app's workspace), so this runs it from there.
import { join } from "node:path";
import { startParityRun } from "../../apps/server/tests/parity/run-guard.js";

startParityRun("bun run parity:record");

const root = join(import.meta.dir, "..", "..");
const child = Bun.spawn(
    [
        process.execPath,
        "--no-env-file",
        "tests/parity/record.ts",
        ...process.argv.slice(2),
    ],
    {
        cwd: join(root, "apps", "server"),
        stdin: "inherit",
        stdout: "inherit",
        stderr: "inherit",
    },
);
process.exit(await child.exited);
