// `bun run test [flags] [paths...]`: every TypeScript test in the repo.
//
// A bare `bun test` at the root is wrong here: it would run the app's tests
// with the root as working directory, so they would read ./src and ./public
// from the wrong place, and without the app's bunfig.toml preload. Each
// workspace's tests run with that workspace as the working directory instead,
// which loads its own bunfig.toml. CI, `bun run check:changed` and the skills
// all call this script, never `bun test`.
//
//   bun run test                         every workspace, in full
//   bun run test apps/web/src/x.test.ts a.test.ts…   only those files (repo-relative)
//   bun run test -t "normalizeIp" apps/web/src/client-ip.test.ts  flags go to every `bun test`
//   bun run test --parallel=1 apps/web    one file at a time (default: one worker per CPU)
//
// Tests do not read the root .env: a real one can hold production secrets. The
// root `test` script starts this file with `bun --no-env-file`, because `bun`
// puts a .env it loads into its own environment and every child inherits that
// (a `--no-env-file` on the child alone would not keep it out).
//
// A name filter (`-t`) goes to every run. `bun test` exits 1 when the pattern
// matches nothing in a run, so a run that only matched nothing does not fail the
// whole run; the run fails when a test fails, or when no run matched anything.

import { join } from "node:path";

export type Workspace = {
    /** Working directory of the run, repo-relative ("." is the root). */
    dir: string;
    /** Only tests below this folder of `dir` belong here. */
    scope?: string;
};

/** Where tests live. Order is the order they run in. */
export const WORKSPACES: readonly Workspace[] = [
    { dir: "packages/tokens" },
    { dir: "packages/contract" },
    { dir: "packages/widgets" },
    // The repo-level tooling: root scripts/ (apps/*/scripts belong to the apps).
    { dir: ".", scope: "scripts" },
    { dir: "apps/web" },
];

export type Run = {
    dir: string;
    /** Arguments for `bun test`, relative to `dir`; empty = discover all. */
    paths: string[];
};

/** The folder a workspace's tests live in, repo-relative. */
const baseOf = (w: Workspace): string => (w.dir === "." ? w.scope! : w.dir);
const owns = (w: Workspace, path: string): boolean =>
    path === baseOf(w) || path.startsWith(`${baseOf(w)}/`);

/**
 * A path under the repo root as its repo-relative form, so an absolute path
 * (a shell completion, an editor) is planned like the relative one. Anything
 * else, including a sibling folder that merely shares the root's prefix, stays
 * as given. Pure.
 */
export function repoRelative(path: string, repo: string): string {
    return path.startsWith(`${repo}/`) ? path.slice(repo.length + 1) : path;
}

/**
 * Which `bun test` runs cover `paths` (repo-relative files or folders); every
 * workspace in full when there are none. Pure: no disk, no processes.
 */
export function planRuns(paths: readonly string[]): {
    runs: Run[];
    unowned: string[];
} {
    if (paths.length === 0) {
        return {
            runs: WORKSPACES.map((w) => ({
                dir: w.dir,
                paths: w.scope ? [`./${w.scope}/`] : [],
            })),
            unowned: [],
        };
    }
    const byDir = new Map<string, string[]>();
    const unowned: string[] = [];
    for (const raw of paths) {
        const path = raw.replace(/^\.\//, "");
        const owner = WORKSPACES.filter((w) => owns(w, path))
            // Longest directory wins: apps/web/scripts is not root scripts/.
            .sort((a, b) => b.dir.length - a.dir.length)[0];
        if (!owner) {
            unowned.push(raw);
            continue;
        }
        const inside =
            owner.dir === "."
                ? path
                : path.slice(Math.min(path.length, owner.dir.length + 1));
        byDir.set(owner.dir, [...(byDir.get(owner.dir) ?? []), `./${inside}`]);
    }
    const runs = WORKSPACES.filter((w) => byDir.has(w.dir)).map((w) => ({
        dir: w.dir,
        paths: byDir.get(w.dir)!,
    }));
    return { runs, unowned };
}

/** `bun test` prints "Ran 12 tests across 3 files." on stderr. */
export function parseRan(text: string): { tests: number; files: number } {
    const m = text.match(/Ran (\d+) tests? across (\d+) files?/);
    return { tests: Number(m?.[1] ?? 0), files: Number(m?.[2] ?? 0) };
}

/**
 * Whether a run exited 1 only because its name filter matched nothing: bun says
 * `error: regex "x" matched 0 tests` and reports no failing test.
 */
export function matchedNothing(text: string, code: number): boolean {
    return (
        code !== 0 &&
        /regex ".*" matched 0 tests/.test(text) &&
        !/^\s*[1-9]\d* fail\b/m.test(text)
    );
}

/**
 * The exit code of the whole run. With a name filter a run that matched
 * nothing is not a failure by itself, but when every run matched nothing the
 * filter found no test at all, which is.
 */
export function overallCode(
    results: readonly { code: number; skipped: boolean }[],
): number {
    const failed = results.some((r) => r.code !== 0 && !r.skipped);
    const allSkipped = results.length > 0 && results.every((r) => r.skipped);
    return failed || allSkipped ? 1 : 0;
}

/**
 * The flags each `bun test` gets: `--parallel` (one worker process per CPU, each
 * file in a fresh global) unless the caller chose a `--parallel=<n>` of their
 * own (`--parallel=1` runs the files one after another). Pure.
 */
export function withParallel(flags: readonly string[]): string[] {
    return flags.some((f) => f === "--parallel" || f.startsWith("--parallel="))
        ? [...flags]
        : ["--parallel", ...flags];
}

async function runOne(
    root: string,
    run: Run,
    flags: readonly string[],
): Promise<{
    code: number;
    skipped: boolean;
    tests: number;
    files: number;
}> {
    const cwd = run.dir === "." ? root : `${root}/${run.dir}`;
    console.log(
        `\n▶ ${run.dir === "." ? "scripts" : run.dir}: bun test ${[...flags, ...run.paths].join(" ")}`.trimEnd(),
    );
    const proc = Bun.spawn(
        [process.execPath, "--no-env-file", "test", ...flags, ...run.paths],
        { cwd, stdin: "inherit", stdout: "inherit", stderr: "pipe" },
    );
    let stderr = "";
    for await (const chunk of proc.stderr) {
        process.stderr.write(chunk);
        stderr += new TextDecoder().decode(chunk);
    }
    const code = await proc.exited;
    return {
        code,
        skipped: matchedNothing(stderr, code),
        ...parseRan(stderr),
    };
}

/**
 * `bun test` options that take their value as the next argument (Bun 1.4.4,
 * `bun test --help`, each tried with a path after it). `--bail`, `--changed`
 * and `--parallel` are left out on purpose: their value is optional and Bun
 * reads it only as `--flag=value`, so a path after them is a path.
 */
const VALUE_FLAGS = new Set([
    "-t",
    "--test-name-pattern",
    "--timeout",
    "--rerun-each",
    "--preload",
    "--retry",
    "--seed",
    "--coverage-reporter",
    "--coverage-dir",
    "--reporter",
    "--reporter-outfile",
    "--max-concurrency",
    "--path-ignore-patterns",
    "--parallel-delay",
    "--shard",
    "--timings",
]);

async function main(): Promise<void> {
    const args = process.argv.slice(2);
    const flags: string[] = [];
    const paths: string[] = [];
    for (let i = 0; i < args.length; i++) {
        const arg = args[i]!;
        if (!arg.startsWith("-")) {
            paths.push(arg);
            continue;
        }
        flags.push(arg);
        if (VALUE_FLAGS.has(arg) && i + 1 < args.length) flags.push(args[++i]!);
    }

    const repo = join(import.meta.dir, "..");
    const { runs, unowned } = planRuns(paths.map((p) => repoRelative(p, repo)));
    if (unowned.length > 0) {
        console.error(
            `not under a test workspace (${WORKSPACES.map(baseOf).join(", ")}): ${unowned.join(", ")}`,
        );
        process.exit(1);
    }

    const results: {
        run: Run;
        code: number;
        skipped: boolean;
        tests: number;
        files: number;
    }[] = [];
    for (const run of runs) {
        results.push({
            run,
            ...(await runOne(repo, run, withParallel(flags))),
        });
    }

    const tests = results.reduce((n, r) => n + r.tests, 0);
    const files = results.reduce((n, r) => n + r.files, 0);
    console.log("\nSummary");
    for (const r of results) {
        console.log(
            `  ${r.code === 0 ? "PASS" : r.skipped ? "SKIP" : "FAIL"}  ${r.run.dir === "." ? "scripts" : r.run.dir}  (${r.tests} tests, ${r.files} files)`,
        );
    }
    console.log(`Ran ${tests} tests across ${files} files in total.`);
    process.exit(overallCode(results));
}

if (import.meta.main) await main();
