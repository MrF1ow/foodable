// The goldens are what the server does *now*. This records again and compares:
// a change in what a tool says or writes fails here until the recording is
// redone on purpose (`bun run parity:record`, `bun run parity:pages`), and the
// diff shows exactly what moved.
//
// The tool recording is also made at another Monday, four weeks on, and must
// be byte-identical to the first (Q39): nothing in it may depend on the day.
// And it is made on a host in another timezone (Tokyo, where the clocks are
// neither New York's nor UTC's, which a CI runner uses): nothing in it may
// depend on the machine either. Every recording process initdb's its own
// Postgres cluster, which takes its TimeZone from the host's TZ, so this is the
// check that the parity database pins its own.
import { afterAll, beforeAll, describe, expect, test } from "bun:test";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
    GOLDENS,
    PAGES_DIR,
    diffTrees,
    maskDigests,
    readTree,
} from "./golden-files.js";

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

// Three recordings, made once for the tests below. Setting them up is the slow
// part (a Postgres cluster each, migrated and seeded), so it is the suite's
// setup, with its own allowance, and the tests only compare.
const SETUP_MS = 600_000;
const here = join(scratch, "tools-now");
const later = join(scratch, "tools-later");
const pagesOut = join(scratch, "pages-now");
const TOKYO = { TZ: "Asia/Tokyo" };
const tokyo = join(scratch, "tools-tokyo");
const pagesTokyo = join(scratch, "pages-tokyo");

beforeAll(async () => {
    await run("tests/parity/record.ts", ["--out", here]);
    // Four weeks on: the same Monday, in the same daylight-saving regime.
    await run("tests/parity/record.ts", [
        "--out",
        later,
        "--now",
        "2026-12-28T14:00:00.000Z",
    ]);
    await run("tests/parity/pages-record.ts", ["--out", pagesOut]);
    await run("tests/parity/record.ts", ["--out", tokyo], TOKYO);
    await run("tests/parity/pages-record.ts", ["--out", pagesTokyo], TOKYO);
}, SETUP_MS);

describe("a recording made now", () => {
    test("matches the committed tool goldens", () => {
        expect(diffTrees(readTree(GOLDENS), readTree(here))).toEqual([]);
    });

    test("is the same on another Monday but for each derived key's digest which hashes the row's time", () => {
        expect(
            diffTrees(
                maskDigests(readTree(here)),
                maskDigests(readTree(later)),
            ),
        ).toEqual([]);
    });

    test("matches the committed page goldens", () => {
        const fresh = readTree(join(pagesOut, "pages"));
        const committed = readTree(join(PAGES_DIR, "pages"));
        expect(diffTrees(committed, fresh)).toEqual([]);
    });

    test("is the same on a host in another timezone: the parity database pins its own (C11)", () => {
        expect(diffTrees(readTree(GOLDENS), readTree(tokyo))).toEqual([]);
    });

    test("the pages are the same on a host in another timezone (C11)", () => {
        expect(
            diffTrees(
                readTree(join(PAGES_DIR, "pages")),
                readTree(join(pagesTokyo, "pages")),
            ),
        ).toEqual([]);
    });
});
