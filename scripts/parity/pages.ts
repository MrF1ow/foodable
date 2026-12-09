// `bun run parity:pages [--out <dir>] [--now <iso>]`
//
// Renders every GET page route as the owner, a member and a signed-in person
// with no household, at the frozen Monday. The recorder lives with the app
// (apps/web/tests/parity/pages-record.ts: it imports the app, which resolves
// from the app's workspace), so this runs it from there.
import { join } from "node:path";
import { startParityRun } from "../../apps/web/tests/parity/run-guard.js";

startParityRun("bun run parity:pages");

const root = join(import.meta.dir, "..", "..");
const child = Bun.spawn(
    [
        process.execPath,
        "--no-env-file",
        "tests/parity/pages-record.ts",
        ...process.argv.slice(2),
    ],
    {
        cwd: join(root, "apps", "web"),
        stdin: "inherit",
        stdout: "inherit",
        stderr: "inherit",
    },
);
process.exit(await child.exited);
