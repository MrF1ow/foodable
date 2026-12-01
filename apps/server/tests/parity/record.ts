// `bun run parity:record [--out <dir>] [--now <iso>]`
//
// Records what today's TypeScript server does: every tool in both protocol
// eras, for the five viewers, with the rows each call changed. Each era runs
// in its own process (`--era` is that child), then the parent folds the two
// into one golden per tool.
import { mkdtempSync, rmSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { writeGoldens } from "./goldens.js";
import { ERAS, recordEra } from "./recorder.js";
import { startParityRun } from "./run-guard.js";

// Before anything starts or is written (C25).
startParityRun("parity:record");

/** A Monday, 09:00 in New York: the instant every recording runs at. */
export const DEFAULT_INSTANT = "2026-11-30T14:00:00.000Z";

function arg(name: string): string | undefined {
    const i = process.argv.indexOf(`--${name}`);
    return i === -1 ? undefined : process.argv[i + 1];
}

const instant = arg("now") ?? process.env.PARITY_NOW ?? DEFAULT_INSTANT;
const out =
    arg("out") ??
    join(
        import.meta.dir,
        "..",
        "..",
        "..",
        "api",
        "tests",
        "parity",
        "goldens",
    );
const era = arg("era");

if (era) {
    // A child: record one era into a scratch file.
    const rec = await recordEra(era as (typeof ERAS)[number], instant);
    writeFileSync(arg("partial")!, JSON.stringify(rec));
    process.exit(0);
}

if (Number.isNaN(Date.parse(instant)))
    throw new Error(`--now is not an instant: ${instant}`);
if (new Date(instant).getUTCDay() !== 1) {
    console.error(
        `note: ${instant} is not a Monday; weekday names will differ from the checked-in goldens`,
    );
}
const scratch = mkdtempSync(join(tmpdir(), "parity-"));
try {
    const partials = [];
    for (const e of ERAS) {
        const partial = join(scratch, `${e}.json`);
        const child = Bun.spawn(
            [
                process.execPath,
                "--no-env-file",
                import.meta.path,
                "--era",
                e,
                "--now",
                instant,
                "--partial",
                partial,
            ],
            {
                stdout: "inherit",
                stderr: "inherit",
                cwd: join(import.meta.dir, "..", ".."),
            },
        );
        const code = await child.exited;
        if (code !== 0)
            throw new Error(`recording the ${e} era failed (${code})`);
        partials.push(JSON.parse(readFileSync(partial, "utf8")));
    }
    await writeGoldens(partials, out, instant);
} finally {
    rmSync(scratch, { recursive: true, force: true });
}
process.exit(0);
