// The page goldens are what the web does *now*. This records them again and
// compares: a change in a page fails here until the recording is redone on
// purpose (`bun run parity:pages`), and the diff shows exactly what moved.
//
// The recording is made as on a host in another timezone (Tokyo, where the
// clocks are neither New York's nor UTC's, which a CI runner uses): nothing in
// the pages may depend on the machine either. The recording process initdb's
// its own Postgres cluster, which takes its TimeZone from the host's TZ, so this
// is also the check that the parity database pins its own. One recording covers
// both: a page that read the host's zone would differ from the committed
// goldens here (a second recording in the host's own zone cost a minute and
// caught nothing this one misses).
//
// The tool goldens are not recorded again: the TypeScript server that made
// them went with the TS server (`parity:record` refuses), and the api's test_parity.py
// replays them instead.
import { afterAll, beforeAll, describe, expect, test } from "bun:test";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { PAGES_DIR, diffTrees, readTree } from "./golden-files.js";

const APP = join(import.meta.dir, "..", "..");
const scratch = mkdtempSync(join(tmpdir(), "parity-fresh-"));
afterAll(() => rmSync(scratch, { recursive: true, force: true }));

async function run(
    script: string,
    args: string[],
    env: Record<string, string> = {},
): Promise<void> {
    const proc = Bun.spawn(
        [process.execPath, "--no-env-file", script, ...args],
        {
            cwd: APP,
            stdout: "pipe",
            stderr: "pipe",
            env: { ...process.env, ...env },
        },
    );
    const [out, err] = await Promise.all([
        new Response(proc.stdout).text(),
        new Response(proc.stderr).text(),
    ]);
    if ((await proc.exited) !== 0) {
        throw new Error(
            `${script} failed:\n${out.slice(-2000)}\n${err.slice(-2000)}`,
        );
    }
}

// One recording, made once for the test below. Setting it up is the slow part
// (a Postgres cluster, migrated and seeded), so it is the suite's setup, with
// its own allowance, and the test only compares.
const SETUP_MS = 600_000;
const TOKYO = { TZ: "Asia/Tokyo" };
const pagesTokyo = join(scratch, "pages-tokyo");

beforeAll(async () => {
    await run("tests/parity/pages-record.ts", ["--out", pagesTokyo], TOKYO);
}, SETUP_MS);

describe("a recording made now, on a host in another timezone", () => {
    test("matches the committed page goldens", () => {
        expect(
            diffTrees(
                readTree(join(PAGES_DIR, "pages")),
                readTree(join(pagesTokyo, "pages")),
            ),
        ).toEqual([]);
    });
});
