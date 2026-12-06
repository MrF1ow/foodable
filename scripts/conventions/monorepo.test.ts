// Guards for the silent breaks of the monorepo move: things that stop working
// without failing a test, because a path they name now matches nothing.
//
// Each test below goes red when its break is put back (the app's paths are
// `apps/web/…` until the web app is renamed, so the plan's final rename only
// changes the constants at the top).
import { describe, expect, test } from "bun:test";
import { existsSync } from "node:fs";
import {
    mkdirSync,
    mkdtempSync,
    readFileSync,
    rmSync,
    writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
    buildImportGraph,
    changedChecks,
    resolveImport,
    workspaceAliases,
} from "../check-changed.ts";
import { planRuns, repoRelative, WORKSPACES } from "../test.ts";
import { PROJECTS } from "../typecheck.ts";
import { classifyPath, MCP_SNAPSHOT } from "./conventions.ts";

/** The app's folder. */
const APP = "apps/web";
const root = join(import.meta.dir, "../..");

function git(...args: string[]): string[] {
    const proc = Bun.spawnSync(["git", ...args], {
        cwd: root,
        stdout: "pipe",
        stderr: "pipe",
    });
    if (proc.exitCode !== 0) {
        throw new Error(`git ${args.join(" ")}: ${proc.stderr.toString()}`);
    }
    return proc.stdout
        .toString()
        .split("\n")
        .filter((p) => p !== "");
}

/** Tracked files plus new ones that are not ignored, so a file the work adds is judged before the commit. */
const tracked = (): string[] =>
    git("ls-files", "--cached", "--others", "--exclude-standard");
const readJson = async (path: string) =>
    JSON.parse(await Bun.file(join(root, path)).text());

describe(".oxlintrc.json", () => {
    test("every override glob matches a tracked file, so no rule is switched off by a move", async () => {
        const config = await readJson(".oxlintrc.json");
        const files = tracked();
        const globs: string[] = config.overrides.flatMap(
            (o: { files: string[] }) => o.files,
        );
        // The override that scopes the repo's own rules to the app: without
        // it no-raw-role-check runs on nothing.
        expect(globs).toContain(`${APP}/src/**/*.ts`);
        for (const glob of globs) {
            const re = new Bun.Glob(glob);
            expect(
                files.some((f) => re.match(f)),
                `override "${glob}" matches no tracked file`,
            ).toBe(true);
        }
    });

    test("the JS plugin and every ignored file path exist", async () => {
        const config = await readJson(".oxlintrc.json");
        for (const plugin of config.jsPlugins as string[]) {
            expect(existsSync(join(root, plugin)), plugin).toBe(true);
        }
        const files = tracked();
        for (const pattern of config.ignorePatterns as string[]) {
            // Folders of dependencies are not tracked; generated files are
            // named here whether or not they are checked in.
            if (pattern.startsWith("node_modules")) continue;
            const re = new Bun.Glob(pattern);
            const hit =
                files.some((f) => re.match(f)) ||
                existsSync(join(root, pattern.replace(/\/\*\*$/, "")));
            expect(hit, `ignore pattern "${pattern}" names nothing`).toBe(true);
        }
    });
});

describe("the version", () => {
    test("the api reads it from the root package.json, the only version", async () => {
        const rootPkg = await readJson("package.json");
        expect(rootPkg.version).toMatch(/^\d+\.\d+\.\d+$/);
        for (const path of [
            `${APP}/package.json`,
            "packages/tokens/package.json",
        ]) {
            expect((await readJson(path)).version, path).toBeUndefined();
        }
        const proc = Bun.spawnSync(
            [
                "uv",
                "run",
                "--frozen",
                "--directory",
                "apps/api",
                "python",
                "-c",
                "from foodable_api.version import version; print(version())",
            ],
            { cwd: root, stdout: "pipe", stderr: "pipe" },
        );
        expect(proc.exitCode, proc.stderr.toString()).toBe(0);
        expect(proc.stdout.toString().trim()).toBe(rootPkg.version);
    });
});

describe("check-changed", () => {
    test("a change to the schema or a manifest selects the full suite, through the root runner", () => {
        for (const path of [
            "db/bootstrap.sql",
            `${APP}/package.json`,
            `${APP}/bunfig.toml`,
            "scripts/test.ts",
        ]) {
            const checks = changedChecks([path], { files: tracked() });
            const test = checks.find((c) => c.id === "test");
            expect(test?.cmd, path).toEqual(["bun", "run", "test"]);
        }
    });

    test("a changed test runs through the root runner, never a bare bun test", () => {
        const checks = changedChecks([`${APP}/src/view/lib/geometry.test.ts`], {
            files: tracked(),
        });
        const cmd = checks.find((c) => c.id === "test")?.cmd ?? [];
        expect(cmd.slice(0, 3)).toEqual(["bun", "run", "test"]);
        expect(cmd).toContain(`${APP}/src/view/lib/geometry.test.ts`);
    });

    test("the import graph follows a workspace package into the app's tests", async () => {
        const files = tracked();
        const aliases = await workspaceAliases(files);
        expect(aliases["@foodable/tokens"]).toBe(
            "packages/tokens/src/tokens.ts",
        );
        expect(aliases["@foodable/tokens/brand"]).toBe(
            "packages/tokens/src/brand.ts",
        );
        expect(
            resolveImport(
                `${APP}/src/index.ts`,
                "@foodable/tokens/brand",
                new Set(files),
                aliases,
            ),
        ).toBe("packages/tokens/src/brand.ts");
        // Without the alias the edge is invisible: a tokens change would pick
        // none of the app tests that import it.
        const graph = await buildImportGraph(files, aliases);
        expect(graph[`${APP}/src/web/shell.test.ts`]).toContain(
            "packages/tokens/src/tokens.ts",
        );
    });

    test("every tracked test file is run by a workspace of bun run test", () => {
        const tests = tracked().filter((f) => f.endsWith(".test.ts"));
        expect(tests.length).toBeGreaterThan(300);
        const orphans = tests.filter((f) => planRuns([f]).unowned.length > 0);
        expect(orphans).toEqual([]);
        for (const w of WORKSPACES) {
            const prefix = w.dir === "." ? `${w.scope}/` : `${w.dir}/`;
            expect(
                tests.some(
                    (f) =>
                        f.startsWith(prefix) &&
                        // root scripts/ must not count the apps' scripts/
                        (w.dir !== "." || !f.startsWith("apps/")),
                ),
                `${w.dir} has no test, or does not exist`,
            ).toBe(true);
        }
    });

    test("bun run test with no paths covers every workspace, each from its own folder", () => {
        const { runs } = planRuns([]);
        expect(runs.map((r) => r.dir)).toEqual(WORKSPACES.map((w) => w.dir));
        // The repo-level scripts/ run is limited to the root folder.
        expect(runs.find((r) => r.dir === ".")?.paths).toEqual(["./scripts/"]);
        expect(planRuns([`${APP}/scripts/nav-check.ts`]).runs).toEqual([
            { dir: APP, paths: ["./scripts/nav-check.ts"] },
        ]);
    });

    test("an absolute path under the repo root is planned as its repo-relative path", () => {
        const repo = "/work/foodable";
        const abs = `${repo}/${APP}/src/widgets.test.ts`;
        expect(repoRelative(abs, repo)).toBe(`${APP}/src/widgets.test.ts`);
        expect(planRuns([repoRelative(abs, repo)])).toEqual({
            runs: [{ dir: APP, paths: ["./src/widgets.test.ts"] }],
            unowned: [],
        });
        // Relative paths, the root itself and paths outside it are left alone.
        expect(repoRelative(`${APP}/x.test.ts`, repo)).toBe(`${APP}/x.test.ts`);
        expect(repoRelative(repo, repo)).toBe(repo);
        expect(repoRelative("/elsewhere/x.test.ts", repo)).toBe(
            "/elsewhere/x.test.ts",
        );
        expect(repoRelative(`${repo}-other/x.test.ts`, repo)).toBe(
            `${repo}-other/x.test.ts`,
        );
    });
});

describe("typecheck", () => {
    test("every tsconfig.json in the tree is a typecheck project", () => {
        const configs = tracked().filter((f) =>
            /(^|\/)tsconfig\.json$/.test(f),
        );
        expect(configs.length).toBeGreaterThan(2);
        expect([...PROJECTS].sort()).toEqual([...configs].sort());
        for (const project of PROJECTS) {
            expect(existsSync(join(root, project)), project).toBe(true);
        }
    });
});

describe(".gitignore", () => {
    test("ignores the generated login page and the preview folder inside the app", () => {
        for (const path of [`${APP}/public/login.html`, `${APP}/tmp/x.png`]) {
            const proc = Bun.spawnSync(["git", "check-ignore", "-q", path], {
                cwd: root,
            });
            expect(proc.exitCode, `${path} is not ignored`).toBe(0);
        }
    });

    test("still ignores the old root paths, which a checkout from before the move keeps", () => {
        // After a pull, git removes the tracked root public/ files but leaves
        // the generated login page and tmp/ the owner already had. They must
        // not turn up as untracked (or in `format:check`, or `git add -A`).
        for (const path of [
            "public/login.html",
            "public/index.html",
            "public/sitemap.xml",
            "public/alternatives/x.html",
            "public/de/x.html",
            "tmp/x.ts",
            "tmp/shots/x.png",
        ]) {
            const proc = Bun.spawnSync(["git", "check-ignore", "-q", path], {
                cwd: root,
            });
            expect(proc.exitCode, `${path} is not ignored`).toBe(0);
        }
    });

    test("the build context still leaves out tmp/, at the root and in the app", async () => {
        const lines = (await Bun.file(join(root, ".dockerignore")).text())
            .split("\n")
            .map((l) => l.trim());
        for (const entry of ["tmp/", `${APP}/tmp/`]) {
            expect(lines, `.dockerignore lacks ${entry}`).toContain(entry);
        }
    });
});

describe("the rules that name paths", () => {
    test("the Contracts rule's snapshot path exists and is a high-blast file", () => {
        expect(existsSync(join(root, MCP_SNAPSHOT))).toBe(true);
        expect(classifyPath(MCP_SNAPSHOT).level).toBe("high");
    });

    test("the flags workflow's path filters name files that exist", async () => {
        const text = await Bun.file(
            join(root, ".github/workflows/flags.yml"),
        ).text();
        const filter = text.split("paths:")[1]!.split("push:")[0]!;
        const listed = [...filter.matchAll(/^\s+- (\S+)\s*$/gm)].map(
            (m) => m[1]!,
        );
        // The detect step greps the same files by regex.
        const pattern = /pattern='\^\((.+)\)\$'/.exec(text)?.[1] ?? "";
        const grepped = pattern.split("|").map((p) => p.replace(/\\\./g, "."));
        expect(listed.length).toBeGreaterThanOrEqual(3);
        expect(grepped.length).toBeGreaterThanOrEqual(3);
        for (const path of [...listed, ...grepped]) {
            expect(existsSync(join(root, path)), `${path} does not exist`).toBe(
                true,
            );
        }
        expect([...listed].sort()).toEqual([...grepped].sort());
    });

    test("the skill the testing docs rely on watches files that exist", async () => {
        const files = tracked();
        const text = await Bun.file(
            join(root, ".claude/skills/foodable-test/SKILL.md"),
        ).text();
        const watches = text.split("watches:")[1]!.split("---")[0]!;
        const entries = [...watches.matchAll(/^\s+- (\S+)\s*$/gm)].map(
            (m) => m[1]!.split("#")[0]!,
        );
        expect(entries.length).toBeGreaterThan(5);
        // Every workspace's scripts are what the skill's commands run, so each
        // `package.json#scripts` must be watched, the root's and the others'.
        const scriptWatches = [
            ...watches.matchAll(/^\s+- (\S+)#scripts\s*$/gm),
        ].map((m) => new Bun.Glob(m[1]!));
        const manifests = files.filter(
            (f) =>
                f === "package.json" ||
                /^(apps|packages)\/[^/]+\/package\.json$/.test(f),
        );
        expect(manifests.length).toBeGreaterThanOrEqual(3);
        // The contract package's one script (`gen`) is run through the root's
        // `contract:gen`, whose manifest is watched. Watching its own manifest is
        // the docs phase's (P20) edit to the skill: drop this entry with it. The
        // widgets package's scripts (`build`, `test`) likewise run through the
        // root's `widgets:build` and `test`.
        const notYetWatched = new Set([
            "packages/contract/package.json",
            "packages/widgets/package.json",
        ]);
        for (const skipped of notYetWatched) {
            expect(
                scriptWatches.some((g) => g.match(skipped)),
                `the skill now watches ${skipped}#scripts: drop it from notYetWatched`,
            ).toBe(false);
        }
        for (const manifest of manifests.filter((m) => !notYetWatched.has(m))) {
            expect(
                scriptWatches.some((g) => g.match(manifest)),
                `the skill does not watch ${manifest}#scripts`,
            ).toBe(true);
        }
        for (const entry of entries) {
            const re = new Bun.Glob(entry);
            expect(
                files.some((f) => re.match(f)),
                `watch "${entry}" matches no tracked file`,
            ).toBe(true);
        }
    });
});

describe("package scripts", () => {
    test("every file a package script runs, and every --cwd, exists", async () => {
        const dirs = [".", APP, "packages/tokens"];
        let checked = 0;
        for (const dir of dirs) {
            const pkg = await readJson(join(dir, "package.json"));
            for (const [name, script] of Object.entries<string>(
                pkg.scripts ?? {},
            )) {
                for (const m of script.matchAll(
                    /(?:^|\s)((?:\.\.?\/)?[\w@./-]+\.(?:ts|js|mjs))(?=\s|$)/g,
                )) {
                    const file = m[1]!;
                    if (file.startsWith("@")) continue;
                    expect(
                        existsSync(join(root, dir, file)),
                        `${dir}/package.json "${name}" runs ${file}, which does not exist`,
                    ).toBe(true);
                    checked++;
                }
                for (const m of script.matchAll(/--cwd\s+(\S+)/g)) {
                    expect(
                        existsSync(join(root, dir, m[1]!, "package.json")),
                        `${dir}/package.json "${name}" uses --cwd ${m[1]}`,
                    ).toBe(true);
                    checked++;
                }
            }
        }
        expect(checked).toBeGreaterThan(20);
    });

    test("every workspace the root names exists and has a package.json", async () => {
        const rootPkg = await readJson("package.json");
        const manifests = tracked().filter((f) =>
            /^(apps|packages)\/[^/]+\/package\.json$/.test(f),
        );
        expect(manifests.length).toBeGreaterThanOrEqual(2);
        for (const w of rootPkg.workspaces as string[]) {
            const glob = new Bun.Glob(`${w}/package.json`);
            expect(
                manifests.some((m) => glob.match(m)),
                `workspace "${w}" matches no package.json`,
            ).toBe(true);
        }
        // And every manifest in apps/ and packages/ is a workspace.
        for (const m of manifests) {
            const dir = m.replace(/\/package\.json$/, "");
            expect(
                (rootPkg.workspaces as string[]).some((w) =>
                    new Bun.Glob(w).match(dir),
                ),
                `${dir} is not in the root's workspaces`,
            ).toBe(true);
        }
    });

    test("the app's test preload files exist (its bunfig.toml is read from its own folder)", async () => {
        const config = Bun.TOML.parse(
            await Bun.file(join(root, APP, "bunfig.toml")).text(),
        ) as { test?: { preload?: string[] } };
        const preload = config.test?.preload ?? [];
        expect(preload.length).toBeGreaterThan(0);
        for (const file of preload) {
            expect(existsSync(join(root, APP, file)), file).toBe(true);
        }
        // The root has no test config: a bare `bun test` there is not a way to run anything.
        const rootConfig = Bun.TOML.parse(
            await Bun.file(join(root, "bunfig.toml")).text(),
        ) as { test?: unknown };
        expect(rootConfig.test).toBeUndefined();
    });
});

describe("the root .env", () => {
    // Bun loads .env from the working directory only, and the app's scripts run
    // from apps/web. Every script that starts the app or reads the database
    // passes the root file explicitly (a missing file is ignored, so the image,
    // which has none, still starts).
    const sandbox = (
        rootScripts: Record<string, string>,
        appScripts: Record<string, string>,
    ) => {
        const dir = mkdtempSync(join(tmpdir(), "foodable-env-"));
        mkdirSync(join(dir, APP, "src"), { recursive: true });
        writeFileSync(
            join(dir, "package.json"),
            JSON.stringify({
                name: "sandbox",
                private: true,
                scripts: rootScripts,
            }),
        );
        writeFileSync(
            join(dir, APP, "package.json"),
            JSON.stringify({
                name: "sandbox-app",
                private: true,
                scripts: appScripts,
            }),
        );
        writeFileSync(
            join(dir, ".env"),
            "FOODABLE_ENV_PROBE=from-the-root-env\n",
        );
        writeFileSync(
            join(dir, APP, "src/index.ts"),
            'console.log("PROBE=" + process.env.FOODABLE_ENV_PROBE);\n',
        );
        return dir;
    };

    test("a dev entry started from a root script reads a variable from the root .env", async () => {
        const rootPkg = await readJson("package.json");
        const appPkg = await readJson(`${APP}/package.json`);
        // The real script lines, run in a stand-in tree of the same shape.
        const dir = sandbox(
            { start: rootPkg.scripts.start },
            { start: appPkg.scripts.start },
        );
        try {
            const env = { ...process.env };
            delete env.FOODABLE_ENV_PROBE;
            const proc = Bun.spawnSync([process.execPath, "run", "start"], {
                cwd: dir,
                env,
                stdout: "pipe",
                stderr: "pipe",
            });
            expect(proc.stdout.toString() + proc.stderr.toString()).toContain(
                "PROBE=from-the-root-env",
            );
        } finally {
            rmSync(dir, { recursive: true, force: true });
        }
    });

    test("every app script that runs a file loads the root .env, and the watch mode does too", async () => {
        const appPkg = await readJson(`${APP}/package.json`);
        const entries = Object.entries<string>(appPkg.scripts).filter(([, s]) =>
            /\bbun\b.*\.ts\b/.test(s),
        );
        expect(entries.length).toBeGreaterThan(8);
        for (const [name, script] of entries) {
            // gen:pages needs no secrets and says so with --no-env-file.
            expect(
                script.includes("--env-file=../../.env") ||
                    script.includes("--no-env-file"),
                `${APP} script "${name}" would not see the root .env`,
            ).toBe(true);
        }
        expect(appPkg.scripts.dev).toContain("--env-file=../../.env --watch");
    });
});

describe("bun run test", () => {
    // The real script line and the real scripts/test.ts, run in a stand-in tree
    // of the same shape (packages/tokens and scripts hold one test each).
    const sandbox = (
        tests: Record<string, string>,
        envFile?: string,
    ): string => {
        const dir = mkdtempSync(join(tmpdir(), "foodable-test-run-"));
        mkdirSync(join(dir, "scripts"), { recursive: true });
        writeFileSync(
            join(dir, "scripts/test.ts"),
            readFileSync(join(root, "scripts/test.ts")),
        );
        for (const [path, source] of Object.entries(tests)) {
            mkdirSync(join(dir, path, ".."), { recursive: true });
            writeFileSync(join(dir, path), source);
        }
        if (envFile !== undefined) writeFileSync(join(dir, ".env"), envFile);
        return dir;
    };

    const run = async (dir: string, args: string[], strip: string[] = []) => {
        const rootPkg = await readJson("package.json");
        writeFileSync(
            join(dir, "package.json"),
            JSON.stringify({
                name: "sandbox",
                private: true,
                scripts: { test: rootPkg.scripts.test },
            }),
        );
        const env = { ...process.env };
        for (const key of strip) delete env[key];
        const proc = Bun.spawnSync([process.execPath, "run", "test", ...args], {
            cwd: dir,
            env,
            stdout: "pipe",
            stderr: "pipe",
        });
        return {
            code: proc.exitCode,
            out: proc.stdout.toString() + proc.stderr.toString(),
        };
    };

    const passing = (name: string) =>
        `import { test } from "bun:test";\ntest("${name}", () => {});\n`;

    test("a value in the root .env never reaches a test", async () => {
        const dir = sandbox(
            {
                "packages/tokens/probe.test.ts": `import { expect, test } from "bun:test";
test("the root .env stays out", () => {
    expect(process.env.FOODABLE_RUN_PROBE).toBeUndefined();
});
`,
            },
            "FOODABLE_RUN_PROBE=leaked\n",
        );
        try {
            const { code, out } = await run(
                dir,
                ["packages/tokens/probe.test.ts"],
                ["FOODABLE_RUN_PROBE"],
            );
            expect(out).toContain("1 pass");
            expect(code).toBe(0);
        } finally {
            rmSync(dir, { recursive: true, force: true });
        }
    });

    test("a value in the root .env never reaches a test through check:changed either", async () => {
        const dir = sandbox(
            {
                "packages/tokens/probe.test.ts": `import { expect, test } from "bun:test";
test("the root .env stays out of check:changed", () => {
    expect(process.env.FOODABLE_RUN_PROBE).toBeUndefined();
});
`,
            },
            "FOODABLE_RUN_PROBE=leaked\n",
        );
        try {
            // check:changed asks git which files exist, and passes its own
            // environment on to `bun run test`.
            mkdirSync(join(dir, "scripts"), { recursive: true });
            writeFileSync(
                join(dir, "scripts/check-changed.ts"),
                readFileSync(join(root, "scripts/check-changed.ts")),
            );
            const init = Bun.spawnSync(["git", "init", "--quiet"], {
                cwd: dir,
            });
            expect(init.exitCode).toBe(0);
            const rootPkg = await readJson("package.json");
            writeFileSync(
                join(dir, "package.json"),
                JSON.stringify({
                    name: "sandbox",
                    private: true,
                    scripts: {
                        test: rootPkg.scripts.test,
                        "check:changed": rootPkg.scripts["check:changed"],
                    },
                }),
            );
            const env = { ...process.env };
            delete env.FOODABLE_RUN_PROBE;
            const proc = Bun.spawnSync(
                [
                    process.execPath,
                    "run",
                    "check:changed",
                    "--paths",
                    "packages/tokens/probe.test.ts",
                ],
                { cwd: dir, env, stdout: "pipe", stderr: "pipe" },
            );
            const out = proc.stdout.toString() + proc.stderr.toString();
            expect(out).toContain("bun run test");
            expect(out).toContain("1 pass");
            expect(out).not.toContain("0 pass");
            expect(out).not.toContain("1 fail");
        } finally {
            rmSync(dir, { recursive: true, force: true });
        }
    });

    test("a name filter that matches nothing in one workspace does not fail the run", async () => {
        const dir = sandbox({
            "packages/tokens/a.test.ts": passing("brand colour"),
            "scripts/b.test.ts": passing("release notes"),
        });
        try {
            const { code, out } = await run(dir, [
                "-t",
                "brand",
                "packages/tokens/a.test.ts",
                "scripts/b.test.ts",
            ]);
            expect(out).toContain("PASS  packages/tokens");
            expect(out).not.toContain("FAIL");
            expect(code).toBe(0);
        } finally {
            rmSync(dir, { recursive: true, force: true });
        }
    });

    test("a name filter that matches nothing anywhere still fails", async () => {
        const dir = sandbox({
            "packages/tokens/a.test.ts": passing("brand colour"),
            "scripts/b.test.ts": passing("release notes"),
        });
        try {
            const { code } = await run(dir, [
                "-t",
                "no-such-test-anywhere",
                "packages/tokens/a.test.ts",
                "scripts/b.test.ts",
            ]);
            expect(code).not.toBe(0);
        } finally {
            rmSync(dir, { recursive: true, force: true });
        }
    });

    test("a bun test flag that takes a separate value never reads it as a path", async () => {
        const dir = sandbox({
            "packages/tokens/a.test.ts": passing("brand colour"),
            "scripts/b.test.ts": passing("release notes"),
        });
        try {
            for (const flags of [
                ["--retry", "2"],
                ["--seed", "7"],
                ["--shard", "1/1"],
                ["--max-concurrency", "4"],
                ["--reporter", "dots"],
                ["--coverage-reporter", "text"],
                ["--path-ignore-patterns", "nothing-matches-this"],
            ]) {
                const { code, out } = await run(dir, [
                    ...flags,
                    "packages/tokens/a.test.ts",
                    "scripts/b.test.ts",
                ]);
                expect(out, flags.join(" ")).toContain("PASS  packages/tokens");
                expect(out, flags.join(" ")).not.toContain(
                    "not under a test workspace",
                );
                expect(code, flags.join(" ")).toBe(0);
            }
            // --bail, --changed and --parallel take a value only as `--flag=value`:
            // a path after them is a path.
            const { code, out } = await run(dir, [
                "--bail",
                "packages/tokens/a.test.ts",
            ]);
            expect(out).toContain("PASS  packages/tokens");
            expect(code).toBe(0);
        } finally {
            rmSync(dir, { recursive: true, force: true });
        }
    });

    test("a failing test still fails the run when a name filter is set", async () => {
        const dir = sandbox({
            "packages/tokens/a.test.ts": `import { expect, test } from "bun:test";
test("brand colour", () => { expect(1).toBe(2); });
`,
            "scripts/b.test.ts": passing("brand notes"),
        });
        try {
            const { code } = await run(dir, [
                "-t",
                "brand",
                "packages/tokens/a.test.ts",
                "scripts/b.test.ts",
            ]);
            expect(code).not.toBe(0);
        } finally {
            rmSync(dir, { recursive: true, force: true });
        }
    });
});

describe("the image and the compose file", () => {
    // The image runs from the app's folder, so a command that names a file
    // names it relative to that folder. Nothing else fails when this drifts:
    // the tests and `docker build` stay green and the container cannot start.
    const dockerfile = async () =>
        (await Bun.file(join(root, "Dockerfile")).text())
            .split("\n")
            .map((l) => l.trim());
    const imageDir = async () => {
        const dirs = (await dockerfile())
            .map((l) => /^WORKDIR\s+(\S+)/.exec(l)?.[1])
            .filter((d): d is string => d !== undefined);
        return dirs[dirs.length - 1]!;
    };
    /** The folder inside the checkout that an image path points at. */
    const inRepo = (imagePath: string) =>
        join(root, imagePath.replace(/^\/app\/?/, ""));
    const appScripts = async (): Promise<Record<string, string>> =>
        (await readJson(`${APP}/package.json`)).scripts;
    /** Whether `bun …` runs a script or a file that exists from `dir`. */
    const startsFrom = async (command: string[], dir: string) => {
        expect(command[0]).toBe("bun");
        const rest = command.slice(1).filter((a) => !a.startsWith("--"));
        if (rest[0] === "run") {
            expect(
                Object.keys(await appScripts()),
                `"bun run ${rest[1]}" is not a script of ${APP}/package.json`,
            ).toContain(rest[1]!);
        } else {
            expect(
                existsSync(join(dir, rest[0]!)),
                `${rest[0]} does not exist under ${dir}`,
            ).toBe(true);
        }
    };

    test("the image's last WORKDIR is the app's folder", async () => {
        expect(await imageDir()).toBe(`/app/${APP}`);
    });

    test("the image's CMD starts a file that exists from that folder", async () => {
        const cmd = (await dockerfile())
            .map((l) => /^CMD\s+(\[.*\])$/.exec(l)?.[1])
            .filter((c): c is string => c !== undefined);
        expect(cmd.length).toBe(1);
        await startsFrom(JSON.parse(cmd[0]!), inRepo(await imageDir()));
    });

    test("the Railway pre-deploy command is a script of the package the image runs from", async () => {
        const text = await Bun.file(join(root, ".railway/railway.ts")).text();
        const command = /preDeploy:\s*"([^"]+)"/.exec(text)?.[1];
        expect(command, "no preDeploy in .railway/railway.ts").toBeDefined();
        expect(inRepo(await imageDir())).toBe(join(root, APP));
        await startsFrom(command!.split(/\s+/), inRepo(await imageDir()));
    });

    test("every workspace's manifest is copied before the install", async () => {
        const lines = await dockerfile();
        // The web reads the api through @foodable/contract since P15, so the root
        // image installs its manifest like every other workspace's.
        const manifests = tracked().filter((f) =>
            /^(apps|packages)\/[^/]+\/package\.json$/.test(f),
        );
        expect(manifests.length).toBeGreaterThanOrEqual(2);
        const install = lines.findIndex((l) => l.startsWith("RUN bun install"));
        expect(install).toBeGreaterThan(-1);
        for (const m of manifests) {
            const copy = lines.findIndex((l) => l.startsWith(`COPY ${m} `));
            expect(copy, `Dockerfile does not COPY ${m}`).toBeGreaterThan(-1);
            expect(copy, `${m} is copied after the install`).toBeLessThan(
                install,
            );
        }
    });

    test("every compose service that builds the image starts what exists from its working folder", async () => {
        const compose = Bun.YAML.parse(
            await Bun.file(join(root, "docker-compose.yml")).text(),
        ) as {
            services: Record<
                string,
                {
                    build?: string | { dockerfile?: string };
                    command?: string[];
                    working_dir?: string;
                }
            >;
        };
        let checked = 0;
        for (const [name, service] of Object.entries(compose.services)) {
            if (service.build === undefined) continue;
            // The migrate step runs the Python runner from the api image (P4,
            // Q56): it starts what that image has, checked below.
            if (
                typeof service.build === "object" &&
                service.build.dockerfile !== undefined &&
                service.build.dockerfile !== "Dockerfile"
            ) {
                continue;
            }
            expect(service.command, `${name} has no command`).toBeDefined();
            const dir = inRepo(service.working_dir ?? (await imageDir()));
            expect(dir, `${name} runs outside the app's folder`).toBe(
                join(root, APP),
            );
            await startsFrom(service.command!, dir);
            checked++;
        }
        expect(checked).toBeGreaterThanOrEqual(1);
    });

    test("every compose file's migrate step runs the Python runner from the api image", async () => {
        for (const file of ["docker-compose.yml", "deploy/compose.yml"]) {
            const compose = Bun.YAML.parse(
                await Bun.file(join(root, file)).text(),
            ) as {
                services: Record<
                    string,
                    { build?: { dockerfile?: string }; command?: string[] }
                >;
            };
            const migrate = compose.services.migrate!;
            expect(migrate.build?.dockerfile, file).toBe(
                "deploy/Dockerfile.api",
            );
            expect(migrate.command, file).toEqual([
                "python",
                "-m",
                "foodable_api.migrate",
            ]);
        }
    });

    test("the reference deploy hands the web no database URL (it opens none)", async () => {
        const compose = Bun.YAML.parse(
            await Bun.file(join(root, "deploy/compose.yml")).text(),
        ) as {
            services: Record<string, { environment?: Record<string, unknown> }>;
        };
        const holders = Object.entries(compose.services)
            .filter(([, s]) => "DATABASE_URL" in (s.environment ?? {}))
            .map(([name]) => name)
            .sort();
        expect(holders).toEqual(["api", "migrate"]);
    });

    test(".dockerignore keeps every workspace's node_modules and the secrets out of the build context", async () => {
        const lines = (await Bun.file(join(root, ".dockerignore")).text())
            .split("\n")
            .map((l) => l.trim());
        // `node_modules` alone would match only the root's; the workspaces'
        // sit one and two levels down. The same goes for `.env`: the app runs
        // in /app/apps/web, where Bun auto-loads one.
        for (const entry of [
            "**/node_modules",
            "**/.env",
            "**/.env.*",
            ".git",
        ]) {
            expect(lines, `.dockerignore lacks ${entry}`).toContain(entry);
        }
    });
});

describe("docs the move touched", () => {
    test("no tracked doc tells the reader to run a test file with a bare `bun test <path>`", async () => {
        const offenders: string[] = [];
        for (const f of tracked().filter((f) => f.endsWith(".md"))) {
            if (!existsSync(join(root, f))) continue;
            const text = await Bun.file(join(root, f)).text();
            for (const m of text.matchAll(
                /\bbun test +(?:\.\/)?[\w./-]+\.ts\b/g,
            )) {
                offenders.push(`${f}: ${m[0]}`);
            }
        }
        expect(offenders).toEqual([]);
    });

    test("the token comments name the paths after the move", async () => {
        const head = async (f: string) =>
            (await Bun.file(join(root, f)).text()).split("\n\n")[0]!;
        const generator = await head("packages/tokens/gen-tokens.ts");
        expect(generator).toContain("packages/tokens/src/tokens.ts");
        expect(generator).toContain("apps/web/public/");
        const tokens = await head("packages/tokens/src/tokens.ts");
        expect(tokens).toContain("packages/tokens/gen-tokens.ts");
        expect(tokens).not.toContain("scripts/gen-tokens.ts");
    });

    test("CLAUDE.md points to the CONTRIBUTING.md naming rules", async () => {
        const text = await Bun.file(join(root, "CLAUDE.md")).text();
        expect(text).toMatch(
            /\[`CONTRIBUTING\.md`\]\(CONTRIBUTING\.md\) \("Naming"\)/,
        );
        expect(await Bun.file(join(root, "CONTRIBUTING.md")).text()).toContain(
            "\n## Naming\n",
        );
    });

    test("the inline comments in a self-hosting command block line up", async () => {
        const text = await Bun.file(join(root, "docs/self-hosting.md")).text();
        let checked = 0;
        for (const m of text.matchAll(/```bash\n([\s\S]*?)```/g)) {
            const columns = m[1]!
                .split("\n")
                .map((line) => line.match(/\S {2,}# /))
                .filter((hit) => hit !== null)
                .map((hit) => hit.index! + hit[0].length - 2);
            if (columns.length > 1) checked++;
            expect(new Set(columns).size, m[1]).toBeLessThanOrEqual(1);
        }
        expect(checked).toBeGreaterThan(0);
    });
});

describe("tests that scan the tree", () => {
    // Four app tests assert that a pattern appears nowhere under src/ or
    // public/. From any other folder their scan finds no files and would pass
    // for nothing; each now fails on an empty scan. Run from the repo root (the
    // wrong folder) they must fail, and say why.
    const cases: [file: string, name: string][] = [
        [`${APP}/src/web/components/field.test.ts`, "hand-writes a visible"],
        [
            `${APP}/src/copy/notices-inline-guard.test.ts`,
            "Possible duplicate link wording",
        ],
        [
            `${APP}/src/web/components/notices.test.ts`,
            "no hand-built allergen or expiry markup",
        ],
        [
            `${APP}/src/public-site.test.ts`,
            "gen:all builds the tokens and login only",
        ],
    ];
    for (const [file, name] of cases) {
        test(`${file} fails when run from the wrong folder`, () => {
            const proc = Bun.spawnSync(
                [
                    process.execPath,
                    "--no-env-file",
                    "test",
                    `./${file}`,
                    "-t",
                    name,
                ],
                { cwd: root, stdout: "pipe", stderr: "pipe" },
            );
            const out = proc.stdout.toString() + proc.stderr.toString();
            expect(proc.exitCode, out).not.toBe(0);
            expect(out).toMatch(/scanned no files|the app tests run from/);
        });
    }
});

describe("the api's toolchain pins", () => {
    test("CI and the api image run the same uv, an exact version", async () => {
        const ci = await Bun.file(
            join(root, ".github/workflows/ci.yml"),
        ).text();
        const image = await Bun.file(
            join(root, "deploy/Dockerfile.api"),
        ).text();
        const inCi =
            /astral-sh\/setup-uv@[^\n]*\n\s+with:\n\s+version: "([^"]+)"/.exec(
                ci,
            )?.[1];
        const inImage = /COPY --from=ghcr\.io\/astral-sh\/uv:(\S+) /.exec(
            image,
        )?.[1];
        expect(inCi, "no setup-uv version in ci.yml").toMatch(
            /^\d+\.\d+\.\d+$/,
        );
        expect(inImage, "no uv image in Dockerfile.api").toMatch(
            /^\d+\.\d+\.\d+$/,
        );
        expect(inImage).toBe(inCi);
    });
});

describe("the api's own wording", () => {
    test("the deploy files, the api and the contract client do not gender the visitor", () => {
        const files = tracked().filter(
            (f) =>
                /^(deploy\/|packages\/contract\/src\/|apps\/api\/foodable_api\/)/.test(
                    f,
                ) && !f.endsWith(".d.ts"),
        );
        expect(files.length).toBeGreaterThan(10);
        const found = files.filter((f) =>
            /\b(his|him|hers)\b/i.test(readFileSync(join(root, f), "utf8")),
        );
        expect(found, 'write "their" for a visitor, not his or her').toEqual(
            [],
        );
    });
});

describe("what the migration docs say about production's runner", () => {
    // Until P19 Railway's pre-deploy runs the TS runner from the root image, with
    // no advisory lock. Five places once said it already ran the Python one.
    const PLACES = [
        "deploy/compose.yml",
        ".github/workflows/ci.yml",
        "docs/agents/migrations.md",
        "scripts/migration-dryrun.ts",
        "scripts/db-rehearse.ts",
    ];
    /** Comment markers and line breaks gone, so a sentence can be matched whole. */
    const flat = async (f: string) =>
        (await Bun.file(join(root, f)).text()).replace(
            /\s*\n\s*(?:#|\/\/)?\s*/g,
            " ",
        );

    test.each(PLACES)(
        "%s says the TS runner runs in production until P19",
        async (file) => {
            const text = await flat(file);
            expect(text).toMatch(
                /until P19,? (?:Railway's pre-deploy|that pre-deploy) runs the TS runner from the root image/i,
            );
            expect(text).toContain("no advisory lock");
            expect(text).toMatch(/from P19,? (?:it runs|as Railway's)/);
        },
    );

    test.each(PLACES)(
        "%s does not say production's pre-deploy already runs the Python runner",
        async (file) => {
            const text = await flat(file);
            expect(text).not.toMatch(/production(?:'s pre-deploy)? runs/);
            expect(text).not.toMatch(
                /pre-deploy command and as compose's `migrate` service/,
            );
        },
    );

    test("docs/agents/migrations.md records the known differences and the name rule", async () => {
        const text = await flat("docs/agents/migrations.md");
        // A non-UTF-8 file is refused where the Bun runner wrote U+FFFD.
        expect(text).toMatch(
            /refuses a file that is not valid UTF-8\. This is a known difference from the Bun runner, which replaced the bad bytes with U\+FFFD/,
        );
        // One leading BOM is dropped, as the Bun runner does.
        expect(text).toContain("one leading BOM dropped");
        // migration-safety judges the verb too, and the message names it.
        expect(text).toContain("<verb>_<object>");
        expect(text).toContain("the one message that names both");
        // The lock wait is unbounded on purpose; a dead holder is dropped by keepalives.
        expect(text).toContain("The wait is not bounded");
        expect(text).toContain("tcp_keepalives_idle/interval/count");
        // A holder that vanished mid-statement is bounded too.
        expect(text).toContain("`tcp_user_timeout` to 60000 ms");
        // Two files with one version are refused; the `$$` identifier gap is a known limit.
        expect(text).toContain(
            "refuses two files that share a 14-digit version",
        );
        expect(text).toContain("rule `duplicate`");
        expect(text).toContain("an identifier containing `$$`");
    });
});
