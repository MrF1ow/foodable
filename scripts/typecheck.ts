// Typecheck gate for CI and `bun run check:changed`.
//
// Covers every TypeScript project in the repo: scripts/ at the root, each app
// and each package, and in them src/, scripts/, the widget tests under public/
// and every *.test.ts. A type error anywhere fails the gate, so tests and
// tooling stay as honest as the app code. A workspace's tsconfig.json must be
// listed in PROJECTS (scripts/conventions/monorepo.test.ts fails when one is
// missing), so a new workspace cannot be left unchecked.
//
// The exit code of each tsc is still inspected, but only to tell "compiled with
// type errors" (2) apart from "tsc could not run at all" (bad config, missing
// binary), which must fail loudly with tsc's own output rather than pass
// silently or masquerade as a list of type errors.

/** Every tsconfig.json that is a typecheck project, repo-relative. */
export const PROJECTS = [
    "tsconfig.json",
    "apps/server/tsconfig.json",
    "packages/tokens/tsconfig.json",
    "packages/contract/tsconfig.json",
    "packages/widgets/tsconfig.json",
];

async function check(project: string): Promise<{
    project: string;
    exitCode: number;
    output: string;
}> {
    const proc = Bun.spawn(
        ["bunx", "tsc", "--noEmit", "--pretty", "false", "-p", project],
        { stdout: "pipe", stderr: "pipe" },
    );
    const [stdout, stderr] = await Promise.all([
        new Response(proc.stdout).text(),
        new Response(proc.stderr).text(),
    ]);
    const exitCode = await proc.exited;
    return { project, exitCode, output: stdout + stderr };
}

async function main(): Promise<void> {
    const results = await Promise.all(PROJECTS.map(check));

    // 0 = clean, 2 = type errors found. Anything else means tsc itself failed.
    const broken = results.filter((r) => r.exitCode !== 0 && r.exitCode !== 2);
    if (broken.length > 0) {
        for (const r of broken) {
            console.error(
                `tsc failed to run for ${r.project} (exit ${r.exitCode}):\n${r.output}`,
            );
        }
        process.exit(1);
    }

    const failed = results.filter((r) => r.exitCode === 2);
    if (failed.length > 0) {
        // Print tsc's diagnostics verbatim (continuation lines included).
        const errorCount = failed
            .flatMap((r) => r.output.split("\n"))
            .filter((line) => / error TS\d+: /.test(line)).length;
        console.error(`Type errors (${errorCount}):\n`);
        for (const r of failed) {
            console.error(`[${r.project}]\n${r.output.trimEnd()}\n`);
        }
        process.exit(1);
    }

    console.log(`project typechecks clean (${PROJECTS.join(", ")})`);
}

if (import.meta.main) await main();
