// A recording made where the parity seams are off is worse than no recording:
// it would run on the real clock and random ids, say "wrote 107 tool goldens",
// exit 0 and, with no --out, replace the committed goldens with unstable ones.
// NODE_ENV=production and APP_ENV=production (the images, or a shell given the
// deploy's variables) turn the seams off, so every command that records
// refuses to start there (C25).
import { afterAll, beforeAll, describe, expect, test } from "bun:test";
import { mkdtempSync, readdirSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { parityRunRefusal } from "./run-guard.js";

const REPO = join(import.meta.dir, "..", "..", "..", "..");

describe("parityRunRefusal", () => {
    test("lets a plain shell and a test run record", () => {
        expect(parityRunRefusal("parity:record", {})).toBeNull();
        expect(
            parityRunRefusal("parity:record", { NODE_ENV: "test" }),
        ).toBeNull();
        expect(
            parityRunRefusal("parity:record", { NODE_ENV: "development" }),
        ).toBeNull();
    });

    test("refuses under NODE_ENV=production and names both variables", () => {
        const text = parityRunRefusal("parity:record", {
            NODE_ENV: "production",
        });
        expect(text).toContain("parity:record");
        expect(text).toContain("NODE_ENV=production");
        expect(text).toContain("APP_ENV");
    });

    test("refuses under APP_ENV=production, even with NODE_ENV=test, and names both variables", () => {
        const text = parityRunRefusal("parity:pages", {
            NODE_ENV: "test",
            APP_ENV: "production",
        });
        expect(text).toContain("parity:pages");
        expect(text).toContain("APP_ENV=production");
        expect(text).toContain("NODE_ENV");
    });

    test("an empty or local APP_ENV is not the deploy, as the seams treat it", () => {
        expect(parityRunRefusal("parity:record", { APP_ENV: "" })).toBeNull();
        expect(
            parityRunRefusal("parity:record", { APP_ENV: "local" }),
        ).toBeNull();
    });
});

type Result = { code: number | null; timedOut: boolean; stderr: string };

/** Run a recording command with a deploy-like environment and see what it does. */
async function runIn(
    cwd: string,
    cmd: string[],
    env: Record<string, string>,
): Promise<Result> {
    const proc = Bun.spawn([process.execPath, "--no-env-file", ...cmd], {
        cwd,
        stdout: "pipe",
        stderr: "pipe",
        // Not the test runner's own environment: no NODE_ENV=test, no parity variables.
        env: {
            PATH: process.env.PATH ?? "",
            HOME: process.env.HOME ?? "",
            ...env,
        },
        // A command that does not refuse would go on to record: stop it.
        timeout: 30_000,
        killSignal: "SIGKILL",
    });
    const [, stderr] = await Promise.all([
        new Response(proc.stdout).text(),
        new Response(proc.stderr).text(),
    ]);
    const code = await proc.exited;
    return { code, timedOut: proc.signalCode === "SIGKILL", stderr };
}

describe("the recording commands in a deploy-like shell (C25)", () => {
    const DEPLOY: Record<string, Record<string, string>> = {
        NODE_ENV: { NODE_ENV: "production" },
        APP_ENV: { APP_ENV: "production" },
    };
    const FIXTURE = join(
        REPO,
        "apps",
        "api",
        "tests",
        "fixtures",
        "passwords.json",
    );
    // What each command is given to write, and what it must leave alone.
    const scratch = mkdtempSync(join(tmpdir(), "parity-guard-"));
    afterAll(() => rmSync(scratch, { recursive: true, force: true }));
    // `retired`: it asked the TypeScript server P18 removed, so it refuses
    // everywhere (exit 2) and says why; the rest refuse under the guard (exit 1).
    const COMMANDS = [
        {
            name: "parity:record",
            cwd: REPO,
            script: "scripts/parity/record.ts",
            retired: true,
        },
        {
            name: "parity:pages",
            cwd: REPO,
            script: "scripts/parity/pages.ts",
            retired: false,
        },
        {
            name: "parity:fixtures",
            cwd: REPO,
            script: "scripts/parity/fixtures.ts",
            retired: true,
        },
        // The wrappers start these; run directly they refuse too.
        {
            name: "the tool recorder",
            cwd: join(REPO, "apps", "web"),
            script: "tests/parity/record.ts",
            retired: true,
        },
        {
            name: "the page recorder",
            cwd: join(REPO, "apps", "web"),
            script: "tests/parity/pages-record.ts",
            retired: false,
        },
    ];
    const results = new Map<string, Result>();
    let fixturesBefore = "";
    beforeAll(async () => {
        fixturesBefore = readFileSync(FIXTURE, "utf8");
        for (const [variable, env] of Object.entries(DEPLOY))
            for (const c of COMMANDS) {
                const out = join(
                    scratch,
                    `${variable}-${c.script.replace(/\W/g, "-")}`,
                );
                const args = c.script.endsWith("fixtures.ts")
                    ? [c.script]
                    : [c.script, "--out", out];
                results.set(
                    `${variable} ${c.name}`,
                    await runIn(c.cwd, args, env),
                );
            }
    }, 120_000);

    for (const variable of Object.keys(DEPLOY)) {
        for (const c of COMMANDS) {
            test(`${c.name} refuses under ${variable}, says why and writes nothing`, () => {
                const r = results.get(`${variable} ${c.name}`)!;
                // Exit 1 from the guard (2 from a retired command), not a kill
                // after it began to record.
                expect(r.timedOut).toBe(false);
                if (c.retired) {
                    expect(r.code).toBe(2);
                    expect(r.stderr).toContain("cannot run");
                } else {
                    expect(r.code).toBe(1);
                    expect(r.stderr).toContain("NODE_ENV");
                    expect(r.stderr).toContain("APP_ENV");
                }
                const wrote = readdirSync(scratch).filter((f) =>
                    f.startsWith(`${variable}-${c.script.replace(/\W/g, "-")}`),
                );
                expect(wrote).toEqual([]);
            });
        }
    }

    test("the committed fixtures are as they were (parity:fixtures wrote nothing)", () => {
        expect(readFileSync(FIXTURE, "utf8")).toBe(fixturesBefore);
    });
});
