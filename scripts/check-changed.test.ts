import { describe, expect, test } from "bun:test";
import {
    buildImportGraph,
    changedChecks,
    parseArgs,
    CHECK_IDS,
    filterChecks,
    resolveImport,
    TEST_RULES,
    WIDGET_INLINE_TS,
    type Check,
} from "./check-changed.ts";
import { INLINE_TS_RE } from "../packages/widgets/build.ts";

// A small stand-in for the working tree: what exists on disk. The pure seam
// never reads it, so these tests need no git and no disk.
const FILES = [
    "apps/web/src/domain/fridge.ts",
    "apps/web/src/domain/fridge.test.ts",
    "apps/web/src/domain/units.ts", // no sibling test
    "apps/web/src/widgets.ts",
    "apps/web/src/widgets.test.ts",
    "apps/web/src/widget-frames.test.ts",
    "packages/tokens/src/brand.ts",
    "packages/tokens/src/brand.test.ts",
    "apps/web/src/app-assets.test.ts",
    "apps/web/src/web/assets.ts",
    "apps/web/src/web/assets.test.ts",
    "apps/web/src/web/client/shell.js",
    "apps/web/src/web/client/v2/kitchen.js",
    "apps/web/public/app/v2/app.css",
    "apps/web/public/app/v2/kitchen.css",
    "packages/tokens/src/tokens.ts",
    "packages/tokens/src/tokens.test.ts",
    "packages/tokens/src/tokens-v2.test.ts",
    "apps/web/src/mcp.test.ts",
    "apps/web/src/mcp.format.test.ts",
    "apps/web/src/mcp/tools/fridge.ts",
    "apps/web/src/mcp/notices-wire.test.ts",
    "apps/web/src/copy/tools.ts",
    "apps/web/src/copy/notices.test.ts",
    "apps/web/src/db/fridge.ts",
    "packages/widgets/src/templates/fridge.html",
    "packages/widgets/macros.test.ts",
    "packages/widgets/import-run.test.ts",
    "packages/widgets/harness.test.ts",
    "apps/web/scripts/widget-harness.ts",
    "apps/web/tests/db/widget-harness.db.test.ts",
    "scripts/check-changed.ts",
    "scripts/check-changed.test.ts",
    "apps/web/scripts/nav-check.ts",
    "scripts/conventions/conventions.test.ts",
    "scripts/conventions/skills.test.ts",
    "apps/web/tests/parity/goldens.test.ts",
    "apps/web/tests/parity/product-score.test.ts",
    "packages/contract/src/schema.test.ts",
    "apps/web/tests/db/today-view.db.test.ts",
    "apps/web/tests/db/recipes-log.db.test.ts",
    "apps/web/tests/support/db.db.test.ts",
    "apps/web/src/web/route-map.test.ts",
    "apps/web/src/web/routes/fridge.test.ts",
    "apps/web/src/web/routes/fridge.ts",
    "apps/web/src/db/household-stores.contract.test.ts",
    "apps/web/src/view/lib/recipe-text.test.ts",
    "apps/web/src/view/lib/recipe-import.test.ts",
    "apps/web/src/view/lib/fixtures/captions/prose.txt",
    "apps/web/src/view/lib/fixtures/social/tiktok.vtt",
    "apps/web/src/misc/data.txt", // an asset nothing maps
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
    "apps/api/pyproject.toml",
    "apps/api/uv.lock",
    "apps/api/foodable_api/core/errors.py",
    "apps/api/foodable_api/migrate/runner.py",
    "apps/api/tests/core/test_errors.py",
    "apps/api/tests/parity/goldens/get_water.json",
    "apps/api/README.md",
    "packages/contract/package.json",
    "packages/contract/openapi.json",
    "packages/contract/src/client.ts",
    "packages/contract/src/client.test.ts",
    "packages/contract/src/schema.d.ts",
    "deploy/Dockerfile.api",
    "deploy/compose.yml",
];

// A small fake import graph (file → files it imports). fridge.ts is imported
// by its own test, by the MCP tool module (which src/mcp.test.ts imports), and
// by a route module with its own test; the db contract test imports it too.
const IMPORTS: Record<string, string[]> = {
    "apps/web/src/domain/fridge.test.ts": ["apps/web/src/domain/fridge.ts"],
    "apps/web/src/mcp/tools/fridge.ts": ["apps/web/src/domain/fridge.ts"],
    "apps/web/src/mcp.test.ts": [
        "apps/web/src/mcp/tools/fridge.ts",
        "apps/web/src/widgets.ts",
    ],
    "apps/web/src/web/routes/fridge.ts": ["apps/web/src/domain/fridge.ts"],
    "apps/web/src/web/routes/fridge.test.ts": [
        "apps/web/src/web/routes/fridge.ts",
    ],
    "apps/web/src/db/household-stores.contract.test.ts": [
        "apps/web/src/domain/fridge.ts",
    ],
    "apps/web/src/widgets.test.ts": ["apps/web/src/widgets.ts"],
    "packages/tokens/src/brand.test.ts": ["packages/tokens/src/brand.ts"],
    "packages/contract/src/client.test.ts": ["packages/contract/src/client.ts"],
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
        const checks = run(["apps/web/src/domain/fridge.ts"]);
        expect(ids(checks)).toEqual(["format", "lint", "typecheck", "test"]);
        expect(byId(checks, "format").cmd).toEqual([
            "bun",
            "fmt",
            "--check",
            "--ignore-unknown",
            "apps/web/src/domain/fridge.ts",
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
            "apps/web/src/db/household-stores.contract.test.ts",
            "apps/web/src/domain/fridge.test.ts",
            "apps/web/src/mcp.test.ts",
            "apps/web/src/web/route-map.test.ts",
            "apps/web/src/web/routes/fridge.test.ts",
            "scripts/conventions/conventions.test.ts",
            "scripts/conventions/skills.test.ts",
        ]);
    });

    test("a changed test file runs itself, once, even with its source", () => {
        const checks = run([
            "apps/web/src/domain/fridge.ts",
            "apps/web/src/domain/fridge.test.ts",
        ]);
        const cmd = byId(checks, "test").cmd;
        expect(
            cmd.filter((a) => a === "apps/web/src/domain/fridge.test.ts"),
        ).toHaveLength(1);
    });

    test("migrations add migration safety against the base, and the dry run", () => {
        const checks = run(["db/migrations/20261110000000_add_thing.sql"], {
            base: "origin/main",
        });
        expect(ids(checks)).toEqual([
            "format",
            "test",
            "api-test",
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

    test("other db files need the dry run and the api tests, nothing more", () => {
        expect(ids(run(["db/bootstrap.sql"]))).toEqual([
            "format",
            "test",
            "api-test",
            "db-dryrun",
        ]);
    });

    test("the migration runner and its callers need the dry run, which applies the files through it", () => {
        for (const path of [
            "apps/api/foodable_api/migrate/runner.py",
            "apps/api/foodable_api/migrate/ledger.py",
            "scripts/lib/pg/python-migrate.ts",
            "scripts/migration-dryrun.ts",
        ]) {
            expect(ids(run([path])), path).toContain("db-dryrun");
        }
        // A python change in the runner's tests alone cannot change what the dry run does.
        expect(
            ids(run(["apps/api/tests/migrate/test_runner.py"])),
        ).not.toContain("db-dryrun");
    });

    test("the migration runner's code runs the api tests", () => {
        for (const path of [
            "apps/api/foodable_api/migrate/runner.py",
            "apps/api/foodable_api/migrate/files.py",
        ]) {
            expect(ids(run([path])), path).toContain("api-test");
        }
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
        const checks = run(["apps/web/src/db/fridge.ts"]);
        expect(byId(checks, "test").cmd).toEqual(["bun", "run", "test"]);
    });

    test.each([
        "scripts/conventions/conventions.ts",
        "package.json",
        "bun.lock",
        "tsconfig.json",
        "bunfig.toml",
        "packages/widgets/src/shared/v2/base.css",
    ])("%s runs the full suite", (path) => {
        expect(byId(run([path]), "test").cmd).toEqual(["bun", "run", "test"]);
    });

    test("a source file with no mapped test falls back to the full suite", () => {
        // src/web/route-map.test.ts scans every source file, but does not cover it
        expect(byId(run(["apps/web/src/domain/units.ts"]), "test").cmd).toEqual(
            ["bun", "run", "test"],
        );
    });

    test("scripts with no test do not trigger the full suite", () => {
        const checks = run(["apps/web/scripts/nav-check.ts"]);
        expect(ids(checks)).toEqual(["format", "lint", "typecheck", "test"]);
        expect(byId(checks, "test").cmd).toEqual([
            "bun",
            "run",
            "test",
            "apps/web/src/web/route-map.test.ts",
            "scripts/conventions/conventions.test.ts",
            "scripts/conventions/skills.test.ts",
        ]);
    });

    test("widget templates map to the widget tests", () => {
        const cmd = byId(
            run(["packages/widgets/src/templates/fridge.html"]),
            "test",
        ).cmd;
        expect(cmd).toEqual([
            "bun",
            "run",
            "test",
            "apps/web/src/widget-frames.test.ts",
            "apps/web/src/widgets.test.ts",
            "packages/widgets/harness.test.ts",
            "packages/widgets/import-run.test.ts",
            "packages/widgets/macros.test.ts",
            "scripts/conventions/conventions.test.ts",
            "scripts/conventions/skills.test.ts",
        ]);
        // html is not typechecked
        expect(
            ids(run(["packages/widgets/src/templates/fridge.html"])),
        ).not.toContain("typecheck");
    });

    test("the parity recordings and their inputs map to the parity tests", () => {
        for (const path of [
            "scripts/parity/seed.sql",
            "scripts/parity/calls.ts",
            "apps/api/tests/parity/goldens/get_meals.json",
            "apps/api/tests/fixtures/passwords.json",
        ]) {
            const cmd = byId(run([path]), "test").cmd;
            expect(cmd).toContain("apps/web/tests/parity/goldens.test.ts");
        }
    });

    test("the files the score and contract tests read map to those tests", () => {
        const reads: [string, string][] = [
            [
                "apps/api/tests/fixtures/product_scores.json",
                "apps/web/tests/parity/product-score.test.ts",
            ],
            [
                "apps/web/scripts/app-preview.ts",
                "apps/web/tests/parity/product-score.test.ts",
            ],
            [
                "packages/contract/openapi.json",
                "packages/contract/src/schema.test.ts",
            ],
        ];
        for (const [path, test] of reads) {
            expect(byId(run([path]), "test").cmd).toContain(test);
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
                "apps/web/src/app-assets.test.ts",
            ]),
        );
    });

    test("an env read in the api's config or the web's source runs the railway variable-list test", () => {
        for (const path of [
            "apps/api/foodable_api/core/config.py",
            "apps/web/src/web/api.ts",
        ]) {
            const checks = changedChecks([path], {
                files: [...FILES, "scripts/conventions/railway-iac.test.ts"],
                imports: IMPORTS,
            });
            expect(byId(checks, "test").cmd).toContain(
                "scripts/conventions/railway-iac.test.ts",
            );
        }
    });

    test("the app's stylesheet, client and token sources run the asset assembly test, which reads them from disk", () => {
        for (const path of [
            "apps/web/public/app/v2/legacy.css",
            "apps/web/public/app/v2/kitchen.css",
            "apps/web/src/web/client/shell.js",
            "apps/web/src/web/client/v2/kitchen.js",
            "packages/tokens/src/tokens.ts",
            "packages/tokens/src/brand.ts",
        ]) {
            expect(byId(run([path]), "test").cmd, path).toContain(
                "apps/web/src/web/assets.test.ts",
            );
        }
    });

    test("the widget harness runs the tests that start it", () => {
        expect(
            byId(run(["apps/web/scripts/widget-harness.ts"]), "test").cmd,
        ).toEqual(
            expect.arrayContaining([
                "apps/web/src/widgets.test.ts",
                "packages/widgets/harness.test.ts",
                "apps/web/tests/db/widget-harness.db.test.ts",
            ]),
        );
    });

    test("src/copy maps to its own tests", () => {
        const checks = changedChecks(["apps/web/src/copy/tools.ts"], {
            files: [...FILES, "apps/web/src/copy/tools.test.ts"],
            imports: IMPORTS,
        });
        expect(byId(checks, "test").cmd).toContain(
            "apps/web/src/copy/tools.test.ts",
        );
    });

    test("a deleted file is not formatted and its missing sibling is not run", () => {
        const checks = changedChecks(["apps/web/src/domain/gone.ts"], {
            files: FILES,
        });
        expect(ids(checks)).toEqual(["typecheck", "test"]);
        expect(byId(checks, "test").cmd).toEqual([
            "bun",
            "run",
            "test",
            "apps/web/src/web/route-map.test.ts",
            "scripts/conventions/conventions.test.ts",
            "scripts/conventions/skills.test.ts",
        ]);
    });

    test("a deleted test file is not run", () => {
        const checks = changedChecks(["apps/web/src/domain/gone.test.ts"], {
            files: FILES,
        });
        expect(ids(checks)).toEqual(["typecheck", "test"]);
        expect(byId(checks, "test").cmd).toEqual([
            "bun",
            "run",
            "test",
            "apps/web/src/web/route-map.test.ts",
            "scripts/conventions/conventions.test.ts",
            "scripts/conventions/skills.test.ts",
        ]);
    });

    test("duplicate paths are collapsed", () => {
        const checks = run([
            "apps/web/src/domain/fridge.ts",
            "apps/web/src/domain/fridge.ts",
        ]);
        expect(byId(checks, "format").cmd.slice(4)).toEqual([
            "apps/web/src/domain/fridge.ts",
        ]);
    });

    test("--all returns every check, whatever changed", () => {
        const checks = changedChecks([], { all: true, base: "abc" });
        expect(checks.map((c) => c.cmd.join(" "))).toEqual([
            "bun run format:check",
            "bun run lint",
            "bun run typecheck",
            "bun run test",
            "bun run api:lint",
            "bun run api:test",
            "bun run contract:check",
            "bun run scripts/migration-safety.ts --base abc",
            "bun run db:dryrun",
        ]);
    });

    test("without a file list the changed files are taken to exist", () => {
        const checks = changedChecks(["apps/web/src/foo.ts"]);
        expect(ids(checks)).toEqual(["format", "lint", "typecheck", "test"]);
        // nothing maps src/foo.ts to a test, so everything runs
        expect(byId(checks, "test").cmd).toEqual(["bun", "run", "test"]);
    });
});

describe("changedChecks: lint", () => {
    test("lints the changed code files, one by one", () => {
        const checks = run([
            "apps/web/src/domain/fridge.ts",
            "docs/self-hosting.md",
        ]);
        expect(byId(checks, "lint").cmd).toEqual([
            "bun",
            "run",
            "lint",
            "--no-error-on-unmatched-pattern",
            "apps/web/src/domain/fridge.ts",
        ]);
    });

    test("docs, json and html alone are not linted", () => {
        expect(ids(run(["docs/self-hosting.md"]))).not.toContain("lint");
        expect(
            ids(run(["packages/widgets/src/templates/fridge.html"])),
        ).not.toContain("lint");
    });

    test("a deleted file is not linted", () => {
        expect(ids(run(["apps/web/src/gone.ts"]))).not.toContain("lint");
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
            run(["apps/web/src/domain/fridge.ts"]),
            "test",
        ).cmd.slice(2);
        // direct importers
        expect(cmd).toContain("apps/web/src/domain/fridge.test.ts");
        expect(cmd).toContain(
            "apps/web/src/db/household-stores.contract.test.ts",
        );
        // through src/web/routes/fridge.ts
        expect(cmd).toContain("apps/web/src/web/routes/fridge.test.ts");
        // through src/mcp/tools/fridge.ts, two hops
        expect(cmd).toContain("apps/web/src/mcp.test.ts");
        // unrelated tests stay out
        expect(cmd).not.toContain("packages/tokens/src/brand.test.ts");
        expect(cmd).not.toContain("apps/web/src/widgets.test.ts");
    });

    test("a mid-chain module selects the tests above it only", () => {
        const cmd = byId(
            run(["apps/web/src/web/routes/fridge.ts"]),
            "test",
        ).cmd.slice(2);
        expect(cmd).toContain("apps/web/src/web/routes/fridge.test.ts");
        expect(cmd).not.toContain("apps/web/src/domain/fridge.test.ts");
        expect(cmd).not.toContain("apps/web/src/mcp.test.ts");
    });

    test("a source with no importing test and no rule still runs everything", () => {
        // src/domain/units.ts is imported by no test in the graph
        expect(byId(run(["apps/web/src/domain/units.ts"]), "test").cmd).toEqual(
            ["bun", "run", "test"],
        );
        // ...but one imported by a test does not
        const cmd = byId(
            run(["apps/web/src/domain/units.ts"], {
                imports: {
                    ...IMPORTS,
                    "packages/tokens/src/brand.test.ts": [
                        "apps/web/src/domain/units.ts",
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
            changedChecks(["apps/web/src/domain/fridge.ts"], {
                files: FILES,
            }),
            "test",
        ).cmd;
        expect(cmd).toContain("apps/web/src/domain/fridge.test.ts");
        expect(cmd).not.toContain("apps/web/src/mcp.test.ts");
    });

    test("a deleted file selects no importers (its edges are stale)", () => {
        const imports = {
            ...IMPORTS,
            "packages/tokens/src/brand.test.ts": [
                "apps/web/src/domain/gone.ts",
            ],
        };
        const cmd = byId(
            changedChecks(["apps/web/src/domain/gone.ts"], {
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
            "apps/web/src/helper.ts",
            "scripts/conventions/conventions.test.ts",
            "scripts/conventions/skills.test.ts",
            ...tests,
        ];
        const imports = Object.fromEntries(
            tests.map((t) => [t, ["apps/web/src/helper.ts"]]),
        );
        expect(
            byId(
                changedChecks(["apps/web/src/helper.ts"], {
                    files,
                    imports,
                }),
                "test",
            ).cmd,
        ).toEqual(["bun", "run", "test"]);

        // 5 of 20 is well under the line
        const few = Object.fromEntries(
            tests.slice(0, 5).map((t) => [t, ["apps/web/src/helper.ts"]]),
        );
        expect(
            byId(
                changedChecks(["apps/web/src/helper.ts"], {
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
            "apps/web/src/a.ts": ["apps/web/src/b.ts"],
            "apps/web/src/b.ts": ["apps/web/src/a.ts"],
            "apps/web/src/a.test.ts": ["apps/web/src/a.ts"],
        };
        const files = [
            "apps/web/src/a.ts",
            "apps/web/src/b.ts",
            "apps/web/src/a.test.ts",
        ];
        expect(
            byId(
                changedChecks(["apps/web/src/b.ts"], { files, imports }),
                "test",
            ).cmd,
        ).toEqual(["bun", "run", "test", "apps/web/src/a.test.ts"]);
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

    test("a doc no test reads stays format only", () => {
        expect(ids(run(["docs/fetcher.md"]))).toEqual(["format"]);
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
            run(["apps/web/src/view/lib/fixtures/captions/prose.txt"]),
            "test",
        ).cmd;
        expect(cmd).toEqual([
            "bun",
            "run",
            "test",
            "apps/web/src/view/lib/recipe-import.test.ts",
            "apps/web/src/view/lib/recipe-text.test.ts",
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
            ["apps/web/src/view/lib/fixtures/social/tiktok.vtt"],
            {
                files,
                imports: IMPORTS,
            },
        );
        expect(byId(checks, "test").cmd).toEqual(["bun", "run", "test"]);
    });

    test("an unmapped .txt asset falls back to the full suite", () => {
        const checks = run(["apps/web/src/misc/data.txt"]);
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
        "apps/web/src/a.ts",
        "apps/web/src/b.tsx",
        "apps/web/src/dir/index.ts",
        "apps/web/src/x.html",
        "apps/web/src/util/c.ts",
        "scripts/s.ts",
    ]);
    const r = (from: string, spec: string) => resolveImport(from, spec, set);

    test(".js specifiers resolve to the .ts source", () => {
        expect(r("apps/web/src/main.ts", "./a.js")).toBe("apps/web/src/a.ts");
        expect(r("apps/web/src/main.ts", "./b.js")).toBe("apps/web/src/b.tsx");
    });

    test("explicit, extensionless and index specifiers", () => {
        expect(r("apps/web/src/main.ts", "./a.ts")).toBe("apps/web/src/a.ts");
        expect(r("apps/web/src/main.ts", "./a")).toBe("apps/web/src/a.ts");
        expect(r("apps/web/src/main.ts", "./dir")).toBe(
            "apps/web/src/dir/index.ts",
        );
        expect(r("apps/web/src/main.ts", "./x.html")).toBe(
            "apps/web/src/x.html",
        );
    });

    test("parent directories and nested importers", () => {
        expect(r("apps/web/src/util/c.ts", "../a.js")).toBe(
            "apps/web/src/a.ts",
        );
        expect(r("apps/web/scripts/t.test.ts", "../src/a.ts")).toBe(
            "apps/web/src/a.ts",
        );
        expect(r("apps/web/src/main.ts", "./util/../a.js")).toBe(
            "apps/web/src/a.ts",
        );
    });

    test("packages, missing files and escapes from the root are null", () => {
        expect(r("apps/web/src/main.ts", "bun:test")).toBeNull();
        expect(
            r("apps/web/src/main.ts", "@modelcontextprotocol/server"),
        ).toBeNull();
        expect(r("apps/web/src/main.ts", "./nope.js")).toBeNull();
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
            only: null,
            skip: [],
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
            only: null,
            skip: [],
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

    test("--only and --skip take known check ids and narrow the checks", () => {
        expect(parseArgs(["--only", "api-test"]).only).toEqual(["api-test"]);
        expect(parseArgs(["--skip=api-test,test"]).skip).toEqual([
            "api-test",
            "test",
        ]);
        // A typo would otherwise run nothing and pass.
        expect(() => parseArgs(["--only", "api-tests"])).toThrow(
            "unknown check api-tests",
        );
        expect(() => parseArgs(["--skip"])).toThrow("--skip needs");
        const checks = changedChecks([], { all: true });
        for (const c of checks)
            expect(CHECK_IDS as readonly string[]).toContain(c.id);
        const ids = (cli: string[]) =>
            filterChecks(checks, parseArgs(cli)).map((c) => c.id);
        expect(ids(["--only", "api-test"])).toEqual(["api-test"]);
        expect(ids(["--skip", "api-test"])).toEqual(
            checks.map((c) => c.id).filter((id) => id !== "api-test"),
        );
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

describe("changedChecks: the role table", () => {
    test("the api's permission module runs the web role-table test", () => {
        const checks = changedChecks(
            ["apps/api/foodable_api/core/permissions.py"],
            { files: ["apps/web/src/view/lib/permissions.test.ts"] },
        );
        expect(byId(checks, "test").cmd).toContain(
            "apps/web/src/view/lib/permissions.test.ts",
        );
    });
});

describe("changedChecks: the flag registry", () => {
    test("the api's flag module runs the web flag-registry test", () => {
        const checks = changedChecks(["apps/api/foodable_api/core/flags.py"], {
            files: ["apps/web/src/view/lib/flags.test.ts"],
        });
        expect(byId(checks, "test").cmd).toContain(
            "apps/web/src/view/lib/flags.test.ts",
        );
    });

    test("the web's flag module runs docs-drift.test.ts", () => {
        const checks = changedChecks(["apps/web/src/view/lib/flags.ts"], {
            files: ["apps/web/src/docs-drift.test.ts"],
        });
        expect(byId(checks, "test").cmd).toContain(
            "apps/web/src/docs-drift.test.ts",
        );
    });
});

describe("changedChecks: additive risk tables", () => {
    test("the api's hand copy runs the generator-path test", () => {
        const checks = changedChecks(
            ["apps/api/foodable_api/domains/foods/service.py"],
            {
                files: ["apps/web/scripts/gen-additive-risk.test.ts"],
            },
        );
        expect(byId(checks, "test").cmd).toContain(
            "apps/web/scripts/gen-additive-risk.test.ts",
        );
    });
});

describe("changedChecks: tests that scan or read the web layer", () => {
    const WEB_TESTS = [
        "apps/web/src/web/components/field.test.ts",
        "apps/web/src/web/turbo-forms.test.ts",
        "apps/web/src/web/components/v2/components-css.test.ts",
        "apps/web/src/web/components/toast.test.ts",
        "apps/web/src/web/components/ui.test.ts",
        "apps/web/src/web/components/notices.test.ts",
    ];
    const files = [
        ...FILES,
        ...WEB_TESTS,
        "apps/web/src/web/pages/household.ts",
    ];
    const testCmd = (paths: string[]) =>
        byId(
            changedChecks(paths, {
                files: [...files, "apps/web/src/web/pages/household.test.ts"],
                imports: IMPORTS,
            }),
            "test",
        ).cmd;

    test("a web page runs the label scan and the Turbo forms test", () => {
        const cmd = testCmd(["apps/web/src/web/pages/household.ts"]);
        expect(cmd).toContain("apps/web/src/web/components/field.test.ts");
        expect(cmd).toContain("apps/web/src/web/turbo-forms.test.ts");
        expect(cmd).toContain("apps/web/src/web/components/ui.test.ts");
        expect(cmd).toContain("apps/web/src/web/components/notices.test.ts");
    });

    test("a route runs the toast scan", () => {
        expect(testCmd(["apps/web/src/web/routes/fridge.ts"])).toContain(
            "apps/web/src/web/components/toast.test.ts",
        );
    });

    test("an app stylesheet runs the tests that read it", () => {
        const cmd = testCmd(["apps/web/public/app/v2/components.css"]);
        expect(cmd).toContain("apps/web/src/web/components/field.test.ts");
        expect(cmd).toContain(
            "apps/web/src/web/components/v2/components-css.test.ts",
        );
    });

    test("the login page runs the Turbo forms test", () => {
        expect(testCmd(["apps/web/public/login.html"])).toContain(
            "apps/web/src/web/turbo-forms.test.ts",
        );
    });

    test("a scanner alone does not cover a file nothing else tests", () => {
        // src/web/pages/household.ts has no sibling, importer or covering rule:
        // the incidental scanners ride along but the full suite still runs.
        const checks = changedChecks(["apps/web/src/web/pages/household.ts"], {
            files,
            imports: {},
        });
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
        "scripts/lib/pg/python-migrate.test.ts":
            "reads only whether apps/api/pyproject.toml exists, to check the wrapper finds the api; a change to python-migrate.ts selects it as its sibling",
        "scripts/lib/pg/pg-temp.test.ts":
            "reads only the files of the temp clusters it makes, never a repo file",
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

describe("changedChecks: the api and its contract", () => {
    const cmd = (checks: Check[], id: string) => byId(checks, id).cmd;

    test("a Python source file lints and tests the api and checks the contract it generates", () => {
        const checks = run(["apps/api/foodable_api/core/errors.py"]);
        expect(ids(checks)).toEqual([
            "format",
            "api-lint",
            "test",
            "api-test",
            "contract",
        ]);
        expect(cmd(checks, "api-lint")).toEqual(["bun", "run", "api:lint"]);
        expect(cmd(checks, "api-test")).toEqual(["bun", "run", "api:test"]);
        expect(cmd(checks, "contract")).toEqual([
            "bun",
            "run",
            "contract:check",
        ]);
        // bun fmt skips what it does not know, so .py is safe to hand it
        expect(cmd(checks, "format").slice(0, 4)).toEqual([
            "bun",
            "fmt",
            "--check",
            "--ignore-unknown",
        ]);
    });

    test("an api source file runs the web's db tests, which render from it", () => {
        // The web's Today, Log, Trends and notices pages are the api's
        // views and services now: a change there must be judged by the tests
        // that drive the real api.
        for (const path of [
            "apps/api/foodable_api/domains/views/service.py",
            "apps/api/foodable_api/domains/nutrition/service.py",
            "apps/api/foodable_api/domains/recipes/service.py",
            "apps/api/foodable_api/core/errors.py",
            "apps/api/pyproject.toml",
            "apps/api/uv.lock",
        ]) {
            const tests = byId(run([path]), "test").cmd;
            expect(tests, path).toContain(
                "apps/web/tests/db/today-view.db.test.ts",
            );
            expect(tests, path).toContain(
                "apps/web/tests/db/recipes-log.db.test.ts",
            );
            expect(tests, path).not.toContain(
                "apps/web/tests/support/db.db.test.ts",
            );
        }
        // The api's own tests and docs reach no page.
        for (const path of [
            "apps/api/tests/core/test_errors.py",
            "apps/api/README.md",
        ]) {
            const test = run([path]).find((c) => c.id === "test");
            expect(test?.cmd ?? [], path).not.toContain(
                "apps/web/tests/db/today-view.db.test.ts",
            );
        }
    });

    test("a Python test lints and tests the api; it does not change the contract", () => {
        const checks = run(["apps/api/tests/core/test_errors.py"]);
        expect(ids(checks)).toEqual(["format", "api-lint", "test", "api-test"]);
    });

    test("the recorded goldens run the api tests but are not linted", () => {
        const checks = run(["apps/api/tests/parity/goldens/get_water.json"]);
        expect(ids(checks)).toContain("api-test");
        expect(ids(checks)).not.toContain("api-lint");
        expect(ids(checks)).not.toContain("contract");
    });

    test("the api's dependencies change everything the api runs", () => {
        for (const path of ["apps/api/pyproject.toml", "apps/api/uv.lock"]) {
            const checks = run([path]);
            expect(ids(checks), path).toEqual(
                expect.arrayContaining(["api-lint", "api-test", "contract"]),
            );
        }
    });

    test("the contract's own files check the contract, and the client typechecks", () => {
        for (const path of [
            "packages/contract/openapi.json",
            "packages/contract/src/schema.d.ts",
        ]) {
            const checks = run([path]);
            expect(ids(checks), path).toContain("contract");
            expect(ids(checks), path).not.toContain("api-lint");
        }
        expect(ids(run(["packages/contract/src/client.ts"]))).toContain(
            "typecheck",
        );
    });

    test("a migration or any other db/ file runs the api tests, which read db/", () => {
        for (const path of [
            "db/migrations/20261110000000_add_thing.sql",
            "db/bootstrap.sql",
        ]) {
            const checks = run([path]);
            expect(ids(checks), path).toContain("api-test");
            expect(ids(checks), path).not.toContain("api-lint");
            expect(ids(checks), path).not.toContain("contract");
        }
    });

    test("the root package.json runs the api tests and the contract check: they are its scripts", () => {
        const checks = run(["package.json"]);
        expect(ids(checks)).toContain("api-test");
        expect(ids(checks)).toContain("contract");
        expect(ids(checks)).not.toContain("api-lint");
    });

    test("the contract client runs the contract's own tests", () => {
        const checks = run(["packages/contract/src/client.ts"]);
        expect(byId(checks, "test").cmd).toContain(
            "packages/contract/src/client.test.ts",
        );
    });

    test("a docs file in the api folder is format only", () => {
        expect(ids(run(["apps/api/README.md"]))).toEqual(["format"]);
    });

    test("the Dockerfiles have no check here: the docker job builds them", () => {
        const checks = run(["deploy/Dockerfile.api", "deploy/Dockerfile.web"]);
        expect(ids(checks)).not.toContain("api-lint");
        expect(ids(checks)).not.toContain("api-test");
    });

    test("ci.yml and the deploy files run monorepo.test.ts: its uv pin and wording guards read them", () => {
        // A Dependabot bump of the uv image or of setup-uv touches one of the two
        // files the pin guard compares, and nothing else.
        const files = [...FILES, "scripts/conventions/monorepo.test.ts"];
        for (const path of [
            ".github/workflows/ci.yml",
            "deploy/Dockerfile.api",
            "deploy/Dockerfile.web",
            "deploy/Caddyfile",
        ]) {
            const checks = changedChecks([path], { files, imports: IMPORTS });
            expect(byId(checks, "test").cmd, path).toContain(
                "scripts/conventions/monorepo.test.ts",
            );
        }
    });

    test("the Caddyfile and compose.yml run the api tests: the Caddy guard reads them", () => {
        for (const path of ["deploy/Caddyfile", "deploy/compose.yml"]) {
            const checks = run([path]);
            expect(ids(checks), path).toContain("api-test");
            expect(ids(checks), path).not.toContain("api-lint");
            expect(ids(checks), path).not.toContain("contract");
        }
    });

    test("a web source file does not run the api tests: they load no TypeScript", () => {
        // The cross-server tests replay the answers recorded at d3bb0311
        // (apps/api/tests/support/ts_recorded.py), which are api files.
        for (const path of [
            "apps/web/src/web/routes/fridge.ts",
            "apps/web/src/view/lib/recipes.ts",
            "apps/web/package.json",
        ]) {
            expect(ids(run([path])), path).not.toContain("api-test");
        }
        expect(
            ids(run(["apps/api/tests/fixtures/ts_answers/run_ts/0.json"])),
        ).toContain("api-test");
    });

    test("the recipe fixtures run the api tests: the recipes tests parse them", () => {
        expect(
            ids(run(["apps/web/src/view/lib/fixtures/captions/prose.txt"])),
        ).toContain("api-test");
    });

    test("the widget build's inputs run the api tests: they read the built widgets", () => {
        // Parity's ui:// hashes and test_resources read packages/widgets/dist; a
        // template-only change must not merge green and turn main's full run red.
        for (const path of [
            "packages/widgets/src/templates/v2/attention.html",
            "packages/widgets/src/shared/v2/ui.js",
            "packages/widgets/src/shared/tokens.css",
            "packages/widgets/build.ts",
            ...WIDGET_INLINE_TS,
        ]) {
            expect(ids(run([path])), path).toContain("api-test");
        }
        // The package's style guide is not a build input.
        expect(ids(run(["packages/widgets/STYLE_GUIDE.md"]))).not.toContain(
            "api-test",
        );
    });

    test("WIDGET_INLINE_TS is exactly what the widget sources inline", async () => {
        const root = `${import.meta.dir}/..`;
        const inlined = new Set<string>();
        const glob = new Bun.Glob("packages/widgets/src/**/*");
        for await (const file of glob.scan({ cwd: root })) {
            const text = await Bun.file(`${root}/${file}`).text();
            for (const m of text.matchAll(INLINE_TS_RE)) inlined.add(m[1]!);
        }
        expect(inlined.size).toBeGreaterThan(0);
        expect([...inlined].sort()).toEqual([...WIDGET_INLINE_TS].sort());
    });

    test("a deleted Python file is not formatted, but the api is still checked", () => {
        const checks = changedChecks(["apps/api/foodable_api/gone.py"], {
            files: FILES,
            imports: IMPORTS,
        });
        expect(ids(checks)).toContain("api-lint");
        expect(ids(checks)).toContain("api-test");
        expect(ids(checks)).not.toContain("format");
    });
});
