import { describe, expect, test } from "bun:test";
import {
    changedChecks,
    parseArgs,
    resolveImport,
    TEST_RULES,
    type Check,
} from "./check-changed.ts";

// A small stand-in for the working tree: what exists on disk. The pure seam
// never reads it, so these tests need no git and no disk.
const FILES = [
    "apps/server/src/domain/fridge.ts",
    "apps/server/src/domain/fridge.test.ts",
    "apps/server/src/domain/units.ts", // no sibling test
    "apps/server/src/widgets.ts",
    "apps/server/src/widgets.test.ts",
    "apps/server/src/widget-frames.test.ts",
    "packages/tokens/src/brand.ts",
    "packages/tokens/src/brand.test.ts",
    "apps/server/src/app-assets.test.ts",
    "packages/tokens/src/tokens.ts",
    "packages/tokens/src/tokens.test.ts",
    "packages/tokens/src/tokens-v2.test.ts",
    "apps/server/src/mcp.test.ts",
    "apps/server/src/mcp.format.test.ts",
    "apps/server/src/mcp/tools/fridge.ts",
    "apps/server/src/mcp/notices-wire.test.ts",
    "apps/server/src/copy/tools.ts",
    "apps/server/src/copy/notices.test.ts",
    "apps/server/src/db/fridge.ts",
    "apps/server/public/widgets/src/templates/fridge.html",
    "apps/server/public/widgets/macros.test.ts",
    "apps/server/public/widgets/import-run.test.ts",
    "scripts/check-changed.ts",
    "scripts/check-changed.test.ts",
    "apps/server/scripts/nav-check.ts",
    "scripts/conventions/conventions.test.ts",
    "scripts/conventions/skills.test.ts",
    "apps/server/src/fetch-safe.test.ts",
    "apps/server/tests/parity/goldens.test.ts",
    "apps/server/tests/parity/pages.test.ts",
    "apps/server/src/flags.test.ts",
    "apps/server/src/web/routes/fridge.test.ts",
    "apps/server/src/web/routes/fridge.ts",
    "apps/server/src/db/household-stores.contract.test.ts",
    "apps/server/src/domain/recipe-text.test.ts",
    "apps/server/src/domain/recipe-import.test.ts",
    "apps/server/src/domain/fixtures/captions/prose.txt",
    "apps/server/src/domain/fixtures/social/tiktok.vtt",
    "apps/server/src/misc/data.txt", // an asset nothing maps
    "docs/self-hosting.md",
    "docs/fetcher.md",
    "README.md",
    "CONTRIBUTING.md",
    "CLAUDE.md",
    "AGENTS.md",
    ".claude/skills/foodable-test/SKILL.md",
    "bun.lock",
    "package.json",
    "db/migrations/20261110000000_add_thing.sql",
    "db/bootstrap.sql",
];

// A small fake import graph (file → files it imports). fridge.ts is imported
// by its own test, by the MCP tool module (which src/mcp.test.ts imports), and
// by a route module with its own test; the db contract test imports it too.
const IMPORTS: Record<string, string[]> = {
    "apps/server/src/domain/fridge.test.ts": [
        "apps/server/src/domain/fridge.ts",
    ],
    "apps/server/src/mcp/tools/fridge.ts": ["apps/server/src/domain/fridge.ts"],
    "apps/server/src/mcp.test.ts": [
        "apps/server/src/mcp/tools/fridge.ts",
        "apps/server/src/widgets.ts",
    ],
    "apps/server/src/web/routes/fridge.ts": [
        "apps/server/src/domain/fridge.ts",
    ],
    "apps/server/src/web/routes/fridge.test.ts": [
        "apps/server/src/web/routes/fridge.ts",
    ],
    "apps/server/src/db/household-stores.contract.test.ts": [
        "apps/server/src/domain/fridge.ts",
    ],
    "apps/server/src/widgets.test.ts": ["apps/server/src/widgets.ts"],
    "packages/tokens/src/brand.test.ts": ["packages/tokens/src/brand.ts"],
};

const run = (
    paths: string[],
    opts: {
        all?: boolean;
        base?: string;
        imports?: Record<string, string[]>;
    } = {},
) => changedChecks(paths, { files: FILES, imports: IMPORTS, ...opts });
const ids = (checks: Check[]) => checks.map((c) => c.id);
const byId = (checks: Check[], id: string) => {
    const check = checks.find((c) => c.id === id);
    if (!check) throw new Error(`no ${id} check in ${ids(checks).join(",")}`);
    return check;
};

describe("changedChecks", () => {
    test("nothing changed means no checks", () => {
        expect(run([])).toEqual([]);
    });

    test("one domain source file: format it, typecheck, run its sibling test", () => {
        const checks = run(["apps/server/src/domain/fridge.ts"]);
        expect(ids(checks)).toEqual(["format", "lint", "typecheck", "test"]);
        expect(byId(checks, "format").cmd).toEqual([
            "bun",
            "fmt",
            "--check",
            "--ignore-unknown",
            "apps/server/src/domain/fridge.ts",
        ]);
        expect(byId(checks, "typecheck").cmd).toEqual([
            "bun",
            "run",
            "typecheck",
        ]);
        expect(byId(checks, "test").cmd).toEqual([
            "bun",
            "run",
            "test",
            "apps/server/src/db/household-stores.contract.test.ts",
            "apps/server/src/domain/fridge.test.ts",
            "apps/server/src/flags.test.ts",
            "apps/server/src/mcp.test.ts",
            "apps/server/src/web/routes/fridge.test.ts",
            "scripts/conventions/conventions.test.ts",
            "scripts/conventions/skills.test.ts",
        ]);
    });

    test("a changed test file runs itself, once, even with its source", () => {
        const checks = run([
            "apps/server/src/domain/fridge.ts",
            "apps/server/src/domain/fridge.test.ts",
        ]);
        const cmd = byId(checks, "test").cmd;
        expect(
            cmd.filter((a) => a === "apps/server/src/domain/fridge.test.ts"),
        ).toHaveLength(1);
    });

    test("migrations add migration safety against the base, and the dry run", () => {
        const checks = run(["db/migrations/20261110000000_add_thing.sql"], {
            base: "origin/main",
        });
        expect(ids(checks)).toEqual([
            "format",
            "test",
            "migration-safety",
            "db-dryrun",
        ]);
        expect(byId(checks, "migration-safety").cmd).toEqual([
            "bun",
            "run",
            "scripts/migration-safety.ts",
            "--base",
            "origin/main",
        ]);
        expect(byId(checks, "db-dryrun").cmd).toEqual([
            "bun",
            "run",
            "db:dryrun",
        ]);
    });

    test("the base reaches the migration safety command", () => {
        const checks = run(["db/migrations/20261110000000_add_thing.sql"], {
            base: "abc123",
        });
        expect(byId(checks, "migration-safety").cmd.slice(-2)).toEqual([
            "--base",
            "abc123",
        ]);
    });

    test("other db files only need the dry run", () => {
        expect(ids(run(["db/bootstrap.sql"]))).toEqual([
            "format",
            "test",
            "db-dryrun",
        ]);
    });

    test("docs-only changes are format only", () => {
        const checks = run(["README.md", "docs/self-hosting.md"]);
        expect(ids(checks)).toEqual(["format"]);
        expect(byId(checks, "format").cmd.slice(4)).toEqual([
            "README.md",
            "docs/self-hosting.md",
        ]);
    });

    test("src/db changes run the full suite", () => {
        const checks = run(["apps/server/src/db/fridge.ts"]);
        expect(byId(checks, "test").cmd).toEqual(["bun", "run", "test"]);
    });

    test.each([
        "scripts/conventions/conventions.ts",
        "package.json",
        "bun.lock",
        "tsconfig.json",
        "bunfig.toml",
        "apps/server/public/widgets/src/shared/v2/base.css",
        "apps/server/src/mcp/tools-list.snapshot.json",
    ])("%s runs the full suite", (path) => {
        expect(byId(run([path]), "test").cmd).toEqual(["bun", "run", "test"]);
    });

    test("a source file with no mapped test falls back to the full suite", () => {
        // src/flags.test.ts scans every source file, but does not cover it
        expect(
            byId(run(["apps/server/src/domain/units.ts"]), "test").cmd,
        ).toEqual(["bun", "run", "test"]);
    });

    test("scripts with no test do not trigger the full suite", () => {
        const checks = run(["apps/server/scripts/nav-check.ts"]);
        expect(ids(checks)).toEqual(["format", "lint", "typecheck", "test"]);
        expect(byId(checks, "test").cmd).toEqual([
            "bun",
            "run",
            "test",
            "apps/server/src/flags.test.ts",
            "scripts/conventions/conventions.test.ts",
            "scripts/conventions/skills.test.ts",
        ]);
    });

    test("widget templates map to the widget tests", () => {
        const cmd = byId(
            run(["apps/server/public/widgets/src/templates/fridge.html"]),
            "test",
        ).cmd;
        expect(cmd).toEqual([
            "bun",
            "run",
            "test",
            "apps/server/public/widgets/import-run.test.ts",
            "apps/server/public/widgets/macros.test.ts",
            "apps/server/src/widget-frames.test.ts",
            "apps/server/src/widgets.test.ts",
            "scripts/conventions/conventions.test.ts",
            "scripts/conventions/skills.test.ts",
        ]);
        // html is not typechecked
        expect(
            ids(run(["apps/server/public/widgets/src/templates/fridge.html"])),
        ).not.toContain("typecheck");
    });

    test("the parity recordings and their inputs map to the parity tests", () => {
        for (const path of [
            "scripts/parity/seed.sql",
            "scripts/parity/calls.ts",
            "apps/api/tests/parity/goldens/get_meals.json",
            "apps/api/tests/fixtures/passwords.json",
            "apps/server/tests/parity/pages/index.owner.html",
            "apps/server/tests/parity/assets.json",
        ]) {
            const cmd = byId(run([path]), "test").cmd;
            expect(cmd).toContain("apps/server/tests/parity/goldens.test.ts");
            expect(cmd).toContain("apps/server/tests/parity/pages.test.ts");
        }
    });

    test("src/tokens.ts and src/brand.ts map to their tests", () => {
        expect(
            byId(run(["packages/tokens/src/tokens.ts"]), "test").cmd,
        ).toEqual(
            expect.arrayContaining([
                "packages/tokens/src/tokens.test.ts",
                "packages/tokens/src/tokens-v2.test.ts",
            ]),
        );
        expect(byId(run(["packages/tokens/src/brand.ts"]), "test").cmd).toEqual(
            expect.arrayContaining([
                "packages/tokens/src/brand.test.ts",
                "apps/server/src/app-assets.test.ts",
            ]),
        );
    });

    test("src/copy and src/mcp map to the MCP tests", () => {
        for (const path of [
            "apps/server/src/copy/tools.ts",
            "apps/server/src/mcp/tools/fridge.ts",
        ]) {
            expect(byId(run([path]), "test").cmd).toEqual(
                expect.arrayContaining([
                    "apps/server/src/mcp.test.ts",
                    "apps/server/src/mcp.format.test.ts",
                ]),
            );
        }
    });

    test("a deleted file is not formatted and its missing sibling is not run", () => {
        const checks = changedChecks(["apps/server/src/domain/gone.ts"], {
            files: FILES,
        });
        expect(ids(checks)).toEqual(["typecheck", "test"]);
        expect(byId(checks, "test").cmd).toEqual([
            "bun",
            "run",
            "test",
            "apps/server/src/flags.test.ts",
            "scripts/conventions/conventions.test.ts",
            "scripts/conventions/skills.test.ts",
        ]);
    });

    test("a deleted test file is not run", () => {
        const checks = changedChecks(["apps/server/src/domain/gone.test.ts"], {
            files: FILES,
        });
        expect(ids(checks)).toEqual(["typecheck", "test"]);
        expect(byId(checks, "test").cmd).toEqual([
            "bun",
            "run",
            "test",
            "apps/server/src/flags.test.ts",
            "scripts/conventions/conventions.test.ts",
            "scripts/conventions/skills.test.ts",
        ]);
    });

    test("duplicate paths are collapsed", () => {
        const checks = run([
            "apps/server/src/domain/fridge.ts",
            "apps/server/src/domain/fridge.ts",
        ]);
        expect(byId(checks, "format").cmd.slice(4)).toEqual([
            "apps/server/src/domain/fridge.ts",
        ]);
    });

    test("--all returns every check, whatever changed", () => {
        const checks = changedChecks([], { all: true, base: "abc" });
        expect(checks.map((c) => c.cmd.join(" "))).toEqual([
            "bun run format:check",
            "bun run lint",
            "bun run typecheck",
            "bun run test",
            "bun run scripts/migration-safety.ts --base abc",
            "bun run db:dryrun",
        ]);
    });

    test("without a file list the changed files are taken to exist", () => {
        const checks = changedChecks(["apps/server/src/foo.ts"]);
        expect(ids(checks)).toEqual(["format", "lint", "typecheck", "test"]);
        // nothing maps src/foo.ts to a test, so everything runs
        expect(byId(checks, "test").cmd).toEqual(["bun", "run", "test"]);
    });
});

describe("changedChecks: lint", () => {
    test("lints the changed code files, one by one", () => {
        const checks = run([
            "apps/server/src/domain/fridge.ts",
            "docs/self-hosting.md",
        ]);
        expect(byId(checks, "lint").cmd).toEqual([
            "bun",
            "run",
            "lint",
            "--no-error-on-unmatched-pattern",
            "apps/server/src/domain/fridge.ts",
        ]);
    });

    test("docs, json and html alone are not linted", () => {
        expect(ids(run(["docs/self-hosting.md"]))).not.toContain("lint");
        expect(
            ids(run(["apps/server/public/widgets/src/templates/fridge.html"])),
        ).not.toContain("lint");
    });

    test("a deleted file is not linted", () => {
        expect(ids(run(["apps/server/src/gone.ts"]))).not.toContain("lint");
    });

    test.each([
        ".oxlintrc.json",
        "scripts/lint-rules/plugin.js",
        // the pinned oxlint version lives here
        "package.json",
        "bun.lock",
    ])(
        "%s re-lints the whole tree: a rule can fail files nobody touched",
        (path) => {
            const files = [
                ...FILES,
                ".oxlintrc.json",
                "scripts/lint-rules/plugin.js",
            ];
            const checks = changedChecks([path], { files });
            expect(byId(checks, "lint").cmd).toEqual(["bun", "run", "lint"]);
        },
    );
});

describe("changedChecks: import graph", () => {
    test("a source file selects its sibling and every transitive importer", () => {
        const cmd = byId(
            run(["apps/server/src/domain/fridge.ts"]),
            "test",
        ).cmd.slice(2);
        // direct importers
        expect(cmd).toContain("apps/server/src/domain/fridge.test.ts");
        expect(cmd).toContain(
            "apps/server/src/db/household-stores.contract.test.ts",
        );
        // through src/web/routes/fridge.ts
        expect(cmd).toContain("apps/server/src/web/routes/fridge.test.ts");
        // through src/mcp/tools/fridge.ts, two hops
        expect(cmd).toContain("apps/server/src/mcp.test.ts");
        // unrelated tests stay out
        expect(cmd).not.toContain("packages/tokens/src/brand.test.ts");
        expect(cmd).not.toContain("apps/server/src/widgets.test.ts");
    });

    test("a mid-chain module selects the tests above it only", () => {
        const cmd = byId(
            run(["apps/server/src/web/routes/fridge.ts"]),
            "test",
        ).cmd.slice(2);
        expect(cmd).toContain("apps/server/src/web/routes/fridge.test.ts");
        expect(cmd).not.toContain("apps/server/src/domain/fridge.test.ts");
        expect(cmd).not.toContain("apps/server/src/mcp.test.ts");
    });

    test("a source with no importing test and no rule still runs everything", () => {
        // src/domain/units.ts is imported by no test in the graph
        expect(
            byId(run(["apps/server/src/domain/units.ts"]), "test").cmd,
        ).toEqual(["bun", "run", "test"]);
        // ...but one imported by a test does not
        const cmd = byId(
            run(["apps/server/src/domain/units.ts"], {
                imports: {
                    ...IMPORTS,
                    "packages/tokens/src/brand.test.ts": [
                        "apps/server/src/domain/units.ts",
                    ],
                },
            }),
            "test",
        ).cmd;
        expect(cmd).toContain("packages/tokens/src/brand.test.ts");
        expect(cmd).not.toEqual(["bun", "run", "test"]);
    });

    test("without a graph only siblings and rules select tests", () => {
        const cmd = byId(
            changedChecks(["apps/server/src/domain/fridge.ts"], {
                files: FILES,
            }),
            "test",
        ).cmd;
        expect(cmd).toContain("apps/server/src/domain/fridge.test.ts");
        expect(cmd).not.toContain("apps/server/src/mcp.test.ts");
    });

    test("a deleted file selects no importers (its edges are stale)", () => {
        const imports = {
            ...IMPORTS,
            "packages/tokens/src/brand.test.ts": [
                "apps/server/src/domain/gone.ts",
            ],
        };
        const cmd = byId(
            changedChecks(["apps/server/src/domain/gone.ts"], {
                files: FILES,
                imports,
            }),
            "test",
        ).cmd;
        expect(cmd).not.toContain("packages/tokens/src/brand.test.ts");
    });

    test("selecting most of the tests just runs the full suite", () => {
        // 20 tests all importing one helper: that is 100% of the suite
        const tests = Array.from({ length: 20 }, (_, i) => `src/t${i}.test.ts`);
        const files = [
            "apps/server/src/helper.ts",
            "scripts/conventions/conventions.test.ts",
            "scripts/conventions/skills.test.ts",
            ...tests,
        ];
        const imports = Object.fromEntries(
            tests.map((t) => [t, ["apps/server/src/helper.ts"]]),
        );
        expect(
            byId(
                changedChecks(["apps/server/src/helper.ts"], {
                    files,
                    imports,
                }),
                "test",
            ).cmd,
        ).toEqual(["bun", "run", "test"]);

        // 5 of 20 is well under the line
        const few = Object.fromEntries(
            tests.slice(0, 5).map((t) => [t, ["apps/server/src/helper.ts"]]),
        );
        expect(
            byId(
                changedChecks(["apps/server/src/helper.ts"], {
                    files,
                    imports: few,
                }),
                "test",
            ).cmd,
        ).toEqual([
            "bun",
            "run",
            "test",
            "scripts/conventions/conventions.test.ts",
            "scripts/conventions/skills.test.ts",
            ...tests.slice(0, 5).sort(),
        ]);
    });

    test("import cycles terminate", () => {
        const imports = {
            "apps/server/src/a.ts": ["apps/server/src/b.ts"],
            "apps/server/src/b.ts": ["apps/server/src/a.ts"],
            "apps/server/src/a.test.ts": ["apps/server/src/a.ts"],
        };
        const files = [
            "apps/server/src/a.ts",
            "apps/server/src/b.ts",
            "apps/server/src/a.test.ts",
        ];
        expect(
            byId(
                changedChecks(["apps/server/src/b.ts"], { files, imports }),
                "test",
            ).cmd,
        ).toEqual(["bun", "run", "test", "apps/server/src/a.test.ts"]);
    });
});

describe("changedChecks: docs that tests read", () => {
    test("CONTRIBUTING.md runs the conventions test and formats", () => {
        const checks = run(["CONTRIBUTING.md"]);
        expect(ids(checks)).toEqual(["format", "test"]);
        expect(byId(checks, "test").cmd).toEqual([
            "bun",
            "run",
            "test",
            "scripts/conventions/conventions.test.ts",
        ]);
    });

    test("CLAUDE.md, AGENTS.md and skills run the skills test", () => {
        for (const path of [
            "CLAUDE.md",
            "AGENTS.md",
            ".claude/skills/foodable-test/SKILL.md",
        ]) {
            const checks = run([path]);
            expect(ids(checks)).toEqual(["format", "test"]);
            expect(byId(checks, "test").cmd).toEqual([
                "bun",
                "run",
                "test",
                "scripts/conventions/skills.test.ts",
            ]);
        }
    });

    test("docs/fetcher.md runs the fetch-safe test; other docs stay format only", () => {
        expect(byId(run(["docs/fetcher.md"]), "test").cmd).toEqual([
            "bun",
            "run",
            "test",
            "apps/server/src/fetch-safe.test.ts",
        ]);
        expect(ids(run(["docs/self-hosting.md"]))).toEqual(["format"]);
    });

    test("a doc next to code does not drop the code's tests", () => {
        const cmd = byId(
            run(["CONTRIBUTING.md", "packages/tokens/src/brand.ts"]),
            "test",
        ).cmd;
        expect(cmd).toEqual(
            expect.arrayContaining([
                "scripts/conventions/conventions.test.ts",
                "scripts/conventions/skills.test.ts",
                "packages/tokens/src/brand.test.ts",
            ]),
        );
    });
});

describe("changedChecks: non-code files under src/ and public/", () => {
    test("a caption fixture runs the tests that read the fixtures", () => {
        const cmd = byId(
            run(["apps/server/src/domain/fixtures/captions/prose.txt"]),
            "test",
        ).cmd;
        expect(cmd).toEqual([
            "bun",
            "run",
            "test",
            "apps/server/src/domain/recipe-import.test.ts",
            "apps/server/src/domain/recipe-text.test.ts",
            "apps/server/src/mcp.test.ts",
            "scripts/conventions/conventions.test.ts",
            "scripts/conventions/skills.test.ts",
        ]);
    });

    test("a fixture whose reader is gone falls back to the full suite", () => {
        // nothing in FILES reads fixtures/social
        const files = FILES.filter(
            (f) =>
                !/(recipe-text|recipe-import|recipe-jsonld|social-readers|db\/recipes|mcp)\.test\.ts$/.test(
                    f,
                ),
        );
        const checks = changedChecks(
            ["apps/server/src/domain/fixtures/social/tiktok.vtt"],
            {
                files,
                imports: IMPORTS,
            },
        );
        expect(byId(checks, "test").cmd).toEqual(["bun", "run", "test"]);
    });

    test("an unmapped .txt asset falls back to the full suite", () => {
        const checks = run(["apps/server/src/misc/data.txt"]);
        expect(byId(checks, "test").cmd).toEqual(["bun", "run", "test"]);
        expect(ids(checks)).not.toContain("typecheck");
    });
});

describe("changedChecks: bun fmt inputs", () => {
    test.each(["bunfig.toml", ".editorconfig", "package.json", "bun.lock"])(
        "%s formats the whole tree",
        (path) => {
            const format = byId(run([path]), "format");
            expect(format.cmd).toEqual(["bun", "run", "format:check"]);
            expect(format.label).toBe("format: whole tree");
        },
    );

    test("whole-tree format still applies when the config was deleted", () => {
        const checks = changedChecks(["bunfig.toml"], { files: FILES });
        expect(byId(checks, "format").cmd).toEqual([
            "bun",
            "run",
            "format:check",
        ]);
    });

    test("ordinary files are still formatted one by one", () => {
        expect(
            byId(run(["packages/tokens/src/brand.ts"]), "format").cmd.slice(
                0,
                4,
            ),
        ).toEqual(["bun", "fmt", "--check", "--ignore-unknown"]);
    });
});

describe("resolveImport", () => {
    const set = new Set([
        "apps/server/src/a.ts",
        "apps/server/src/b.tsx",
        "apps/server/src/dir/index.ts",
        "apps/server/src/x.html",
        "apps/server/src/util/c.ts",
        "scripts/s.ts",
    ]);
    const r = (from: string, spec: string) => resolveImport(from, spec, set);

    test(".js specifiers resolve to the .ts source", () => {
        expect(r("apps/server/src/main.ts", "./a.js")).toBe(
            "apps/server/src/a.ts",
        );
        expect(r("apps/server/src/main.ts", "./b.js")).toBe(
            "apps/server/src/b.tsx",
        );
    });

    test("explicit, extensionless and index specifiers", () => {
        expect(r("apps/server/src/main.ts", "./a.ts")).toBe(
            "apps/server/src/a.ts",
        );
        expect(r("apps/server/src/main.ts", "./a")).toBe(
            "apps/server/src/a.ts",
        );
        expect(r("apps/server/src/main.ts", "./dir")).toBe(
            "apps/server/src/dir/index.ts",
        );
        expect(r("apps/server/src/main.ts", "./x.html")).toBe(
            "apps/server/src/x.html",
        );
    });

    test("parent directories and nested importers", () => {
        expect(r("apps/server/src/util/c.ts", "../a.js")).toBe(
            "apps/server/src/a.ts",
        );
        expect(r("apps/server/scripts/t.test.ts", "../src/a.ts")).toBe(
            "apps/server/src/a.ts",
        );
        expect(r("apps/server/src/main.ts", "./util/../a.js")).toBe(
            "apps/server/src/a.ts",
        );
    });

    test("packages, missing files and escapes from the root are null", () => {
        expect(r("apps/server/src/main.ts", "bun:test")).toBeNull();
        expect(
            r("apps/server/src/main.ts", "@modelcontextprotocol/server"),
        ).toBeNull();
        expect(r("apps/server/src/main.ts", "./nope.js")).toBeNull();
        expect(r("a.ts", "../../x.ts")).toBeNull();
    });
});

describe("parseArgs", () => {
    test("defaults", () => {
        expect(parseArgs([])).toEqual({
            base: "origin/main",
            list: false,
            all: false,
            json: false,
            paths: null,
        });
    });

    test("flags and both --base spellings", () => {
        expect(
            parseArgs(["--list", "--all", "--json", "--base", "HEAD"]),
        ).toEqual({
            base: "HEAD",
            list: true,
            all: true,
            json: true,
            paths: null,
        });
        expect(parseArgs(["--base=abc"]).base).toBe("abc");
    });

    test("--paths takes a comma-separated list, both spellings", () => {
        expect(parseArgs(["--paths", "a.ts, b.ts,"]).paths).toEqual([
            "a.ts",
            "b.ts",
        ]);
        expect(parseArgs(["--paths=a.ts"]).paths).toEqual(["a.ts"]);
        expect(() => parseArgs(["--paths"])).toThrow("--paths needs");
    });

    test("rejects unknown flags and a missing --base value", () => {
        expect(() => parseArgs(["--nope"])).toThrow("unknown argument");
        expect(() => parseArgs(["--base"])).toThrow("--base needs a ref");
    });
});

describe("changedChecks: edges the import graph cannot see", () => {
    test("a migration runs the full suite (describeDb tests migrate from db/)", () => {
        const checks = run(["db/migrations/20990101000000_x.sql"]);
        expect(byId(checks, "test").cmd).toEqual(["bun", "run", "test"]);
        expect(ids(checks)).toContain("migration-safety");
        expect(ids(checks)).toContain("db-dryrun");
    });

    test("db/bootstrap.sql runs the full suite", () => {
        expect(byId(run(["db/bootstrap.sql"]), "test").cmd).toEqual([
            "bun",
            "run",
            "test",
        ]);
    });

    test("a deleted watched path still runs the skills test", () => {
        const checks = changedChecks(["Dockerfile"], { files: FILES });
        expect(byId(checks, "test").cmd).toContain(
            "scripts/conventions/skills.test.ts",
        );
    });
});

describe("changedChecks: lint rules", () => {
    test("a deleted rule file re-lints the tree and runs the rule test", () => {
        const files = [...FILES, "scripts/lint-rules/rules.test.ts"];
        const checks = changedChecks(["scripts/lint-rules/rules/gone.js"], {
            files,
        });
        expect(byId(checks, "lint").label).toBe("lint: whole tree");
        expect(byId(checks, "test").cmd).toContain(
            "scripts/lint-rules/rules.test.ts",
        );
    });
});

describe("changedChecks: tests that scan or read the web layer", () => {
    const WEB_TESTS = [
        "apps/server/src/web/components/field.test.ts",
        "apps/server/src/web/turbo-forms.test.ts",
        "apps/server/src/web/components/v2/components-css.test.ts",
        "apps/server/src/web/components/toast.test.ts",
        "apps/server/src/web/components/ui.test.ts",
        "apps/server/src/web/components/notices.test.ts",
    ];
    const files = [
        ...FILES,
        ...WEB_TESTS,
        "apps/server/src/web/pages/household.ts",
    ];
    const testCmd = (paths: string[]) =>
        byId(
            changedChecks(paths, {
                files: [
                    ...files,
                    "apps/server/src/web/pages/household.test.ts",
                ],
                imports: IMPORTS,
            }),
            "test",
        ).cmd;

    test("a web page runs the label scan and the Turbo forms test", () => {
        const cmd = testCmd(["apps/server/src/web/pages/household.ts"]);
        expect(cmd).toContain("apps/server/src/web/components/field.test.ts");
        expect(cmd).toContain("apps/server/src/web/turbo-forms.test.ts");
        expect(cmd).toContain("apps/server/src/web/components/ui.test.ts");
        expect(cmd).toContain("apps/server/src/web/components/notices.test.ts");
    });

    test("a route runs the toast scan", () => {
        expect(testCmd(["apps/server/src/web/routes/fridge.ts"])).toContain(
            "apps/server/src/web/components/toast.test.ts",
        );
    });

    test("an app stylesheet runs the tests that read it", () => {
        const cmd = testCmd(["apps/server/public/app/v2/components.css"]);
        expect(cmd).toContain("apps/server/src/web/components/field.test.ts");
        expect(cmd).toContain(
            "apps/server/src/web/components/v2/components-css.test.ts",
        );
    });

    test("the login page runs the Turbo forms test", () => {
        expect(testCmd(["apps/server/public/login.html"])).toContain(
            "apps/server/src/web/turbo-forms.test.ts",
        );
    });

    test("a scanner alone does not cover a file nothing else tests", () => {
        // src/web/pages/household.ts has no sibling, importer or covering rule:
        // the incidental scanners ride along but the full suite still runs.
        const checks = changedChecks(
            ["apps/server/src/web/pages/household.ts"],
            {
                files,
                imports: {},
            },
        );
        expect(byId(checks, "test").cmd).toEqual(["bun", "run", "test"]);
    });
});

// Every test that reads files from the repo must be selected when what it
// reads changes. The import graph cannot see a file read from disk, so each
// such test is either named by a TEST_RULES row or listed here with the reason
// the graph or FULL_SUITE already covers it. A new test that reads a repo path
// fails this until one of the two is done.
describe("changedChecks: tests that read files are mapped", () => {
    const READS =
        /readFileSync\(|Bun\.file\(|readFile\(|readdirSync\(|readdir\(|new Glob\(|Bun\.Glob/;

    const EXEMPT: Record<string, string> = {
        "scripts/check-changed.test.ts":
            "reads the tracked tree only to build this guard; a change to check-changed.ts selects it as its sibling",
        "apps/server/src/db/migrate.test.ts":
            "reads db/migrations/ and db/bootstrap.sql, and src/db/ changes; FULL_SUITE already runs everything for all three",
        "apps/server/src/mcp/tools/ids-in-text.db.test.ts":
            "reads only src/mcp/tools-list.snapshot.json, which is in FULL_SUITE",
        "apps/server/src/db/testing/pg-temp.test.ts":
            "reads only the postmaster.pid of a temp cluster it starts, never a repo file; src/db/ changes already run FULL_SUITE",
    };

    const tracked = (): string[] => {
        const proc = Bun.spawnSync(["git", "ls-files", "*.test.ts"], {
            cwd: `${import.meta.dir}/..`,
            stdout: "pipe",
            stderr: "pipe",
        });
        if (proc.exitCode !== 0) {
            throw new Error(`git ls-files failed: ${proc.stderr.toString()}`);
        }
        return proc.stdout
            .toString()
            .split("\n")
            .filter((p) => p !== "");
    };

    const named = (path: string) => TEST_RULES.some((r) => r.tests.test(path));

    test("each is named by a TEST_RULES row or exempt with a reason", async () => {
        const unmapped: string[] = [];
        for (const path of tracked()) {
            if (EXEMPT[path] !== undefined || named(path)) continue;
            const text = await Bun.file(`${import.meta.dir}/../${path}`).text();
            if (READS.test(text)) unmapped.push(path);
        }
        expect(unmapped).toEqual([]);
    });

    test("the exempt list holds only real, unnamed readers with a reason", async () => {
        const all = new Set(tracked());
        for (const [path, reason] of Object.entries(EXEMPT)) {
            expect(all.has(path), `${path} is not a tracked test`).toBe(true);
            expect(reason.length, `${path} needs a reason`).toBeGreaterThan(10);
            expect(named(path), `${path} is named by a rule: drop it`).toBe(
                false,
            );
            const text = await Bun.file(`${import.meta.dir}/../${path}`).text();
            expect(READS.test(text), `${path} reads nothing: drop it`).toBe(
                true,
            );
        }
    });
});
