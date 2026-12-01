import { describe, expect, test } from "bun:test";
import {
    DOMAIN_NAMES,
    GRANDFATHERED,
    namingViolations,
    pathProblem,
    WELL_KNOWN_FILES,
} from "./naming.ts";

const root = `${import.meta.dir}/../..`;

// Tracked files and the new ones a commit is about to add (not the ignored
// ones): a misnamed file fails the run that creates it, not the one after the
// commit.
function trackedPaths(): string[] {
    const proc = Bun.spawnSync(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        { cwd: root, stdout: "pipe", stderr: "pipe" },
    );
    if (proc.exitCode !== 0) throw new Error(proc.stderr.toString());
    return proc.stdout
        .toString()
        .split("\n")
        .filter((p) => p !== "");
}

describe("namingViolations", () => {
    test("the Python side (apps/api) is snake_case, and kebab-case there is refused", () => {
        expect(
            namingViolations([
                "apps/api/tests/parity/goldens/add_fridge_item.json",
                "apps/api/tests/parity/test_parity.py",
                "apps/api/foodable_api/domains/kitchen/service.py",
            ]),
        ).toEqual([]);
        expect(
            pathProblem("apps/api/foodable_api/core/rate-limit.py"),
        ).toContain("snake_case");
        // Recorded parity data mirrors tool names, URL paths and viewer ids.
        expect(
            pathProblem(
                "apps/server/tests/parity/pages/api/foods/search/milk.owner.html",
            ),
        ).toBeNull();
        expect(
            pathProblem("apps/api/tests/parity/goldens/oauth/token-use.json"),
        ).toBeNull();
        expect(
            pathProblem("apps/server/src/domain/add_fridge_item.ts"),
        ).toContain("kebab-case");
    });

    test("the api's Python names: dunder files are allowed, anything else is snake_case", () => {
        expect(
            namingViolations([
                "apps/api/foodable_api/__init__.py",
                "apps/api/foodable_api/__main__.py",
                "apps/api/foodable_api/core/rate_limit.py",
                "apps/api/tests/conftest.py",
                "apps/api/pyproject.toml",
                "apps/api/uv.lock",
                "apps/api/.python-version",
            ]),
        ).toEqual([]);
        for (const path of [
            "apps/api/foodable_api/coreStuff/db.py",
            "apps/api/foodable_api/core/RateLimit.py",
            "apps/api/foodable_api/core/__private.py",
            "apps/api/foodable_api/core/rate-limit.py",
        ]) {
            expect(pathProblem(path), path).not.toBeNull();
        }
    });

    test("a private Python module may start with one underscore, as PEP 8 and ruff's N rules allow", () => {
        expect(
            namingViolations([
                "apps/api/foodable_api/core/_private.py",
                "apps/api/foodable_api/core/_sql_text.py",
                "apps/api/foodable_api/_private.py",
            ]),
        ).toEqual([]);
        for (const path of [
            // two underscores are the dunder form, which only __init__ and __main__ use
            "apps/api/foodable_api/core/__private.py",
            "apps/api/foodable_api/core/__init__x.py",
            // an underscore alone, or trailing, is not a name
            "apps/api/foodable_api/core/_.py",
            "apps/api/foodable_api/core/private_.py",
            // a folder is not a module: its name stays plain snake_case
            "apps/api/foodable_api/_private/db.py",
            // and the underscore does not excuse another case
            "apps/api/foodable_api/core/_Private.py",
            "apps/api/foodable_api/core/_private-x.py",
        ]) {
            expect(pathProblem(path), path).not.toBeNull();
        }
    });

    test("the test of a private module is test_<name>.py and mirrors _<name>.py", () => {
        const source = [
            "apps/api/foodable_api/core/_sql_text.py",
            "apps/api/foodable_api/core/errors.py",
        ];
        expect(
            namingViolations([
                ...source,
                "apps/api/tests/core/test_sql_text.py",
            ]),
        ).toEqual([]);
        // the underscore does not make a missing module exist
        expect(
            namingViolations([
                ...source,
                "apps/api/tests/core/test_other_text.py",
            ]),
        ).toHaveLength(1);
        // the double underscore form of the test name is still refused
        expect(
            namingViolations([
                ...source,
                "apps/api/tests/core/test__sql_text.py",
            ]),
        ).toHaveLength(1);
    });

    test("a Python test is tests/<path>/test_<name>.py, in a folder that mirrors the package", () => {
        const source = [
            "apps/api/foodable_api/main.py",
            "apps/api/foodable_api/core/errors.py",
            "apps/api/foodable_api/domains/water/service.py",
        ];
        const ok = [
            "apps/api/tests/test_main.py",
            "apps/api/tests/core/test_errors.py",
            "apps/api/tests/domains/water/test_service.py",
            // helpers and the black-box suites are not tests of one module
            "apps/api/tests/conftest.py",
            "apps/api/tests/support/pg.py",
            "apps/api/tests/mcp/test_http.py",
            "apps/api/tests/parity/test_parity.py",
        ];
        expect(namingViolations([...source, ...ok])).toEqual([]);
        for (const bad of [
            // not named test_<name>.py
            "apps/api/tests/core/errors_test.py",
            "apps/api/tests/core/errors.py",
            // a folder that mirrors nothing in the package
            "apps/api/tests/cor/test_errors.py",
            "apps/api/tests/domains/water/extra/test_service.py",
            // the folder exists but the module does not: it tests nothing
            "apps/api/tests/core/test_nothing.py",
            "apps/api/tests/domains/water/test_other.py",
            // the same at the top of the package, where tests/test_*.py are checked too
            "apps/api/tests/test_nothing.py",
        ]) {
            const problems = namingViolations([...source, bad]);
            expect(problems.length, bad).toBe(1);
            expect(problems[0], bad).toContain(bad);
        }
    });

    test("the black-box suites are exempt from the mirror rule by an explicit list", () => {
        for (const path of [
            "apps/api/tests/mcp/test_http.py",
            "apps/api/tests/parity/test_goldens.py",
            "apps/api/tests/fixtures/test_ids.py",
        ]) {
            expect(namingViolations([path]), path).toEqual([]);
        }
        // a folder is not exempt just because it is new
        expect(
            namingViolations(["apps/api/tests/blackbox/test_http.py"]),
        ).toHaveLength(1);
    });

    test("a Python test that names a module reports which module it expects", () => {
        const [problem] = namingViolations([
            "apps/api/foodable_api/core/errors.py",
            "apps/api/tests/core/test_nothing.py",
        ]);
        expect(problem).toContain("apps/api/foodable_api/core/nothing.py");
    });

    test("a domain package holds only the fixed modules, and only the fixed domains exist", () => {
        const base = "apps/api/foodable_api/domains";
        expect(
            namingViolations(
                [
                    "__init__.py",
                    "schemas.py",
                    "service.py",
                    "repository.py",
                    "routes.py",
                    "tools.py",
                    "jobs.py",
                ].map((f) => `${base}/water/${f}`),
            ),
        ).toEqual([]);
        for (const bad of [
            `${base}/water/helpers.py`,
            `${base}/water/utils/units.py`,
            `${base}/pantry/service.py`,
            `${base}/service.py`,
        ]) {
            expect(pathProblem(bad), bad).not.toBeNull();
        }
        // every domain I2 names is allowed
        for (const name of DOMAIN_NAMES) {
            expect(pathProblem(`${base}/${name}/service.py`), name).toBeNull();
        }
        expect(DOMAIN_NAMES.length).toBe(14);
    });

    test("accepts kebab-case folders and files, dotted test names and the well-known files", () => {
        expect(
            namingViolations([
                "apps/server/src/web/route-map.ts",
                "apps/server/src/domain/fridge.test.ts",
                "apps/server/src/db/fridge.db.test.ts",
                "packages/tokens/gen-tokens.ts",
                "apps/server/public/widgets/src/templates/v2/week-plan.html",
                "apps/server/src/domain/__snapshots__/product-score.test.ts.snap",
                "docs/agents/mcp-server.md",
                "README.md",
                "CONTRIBUTING.md",
                "SECURITY_MODEL.md",
                ".claude/skills/foodable-test/SKILL.md",
                ".github/ISSUE_TEMPLATE/bug.yml",
                "deploy/Dockerfile.api",
                "deploy/Caddyfile",
                ".env.example",
                "db/migrations/20261130120000_add_thing.sql",
            ]),
        ).toEqual([]);
    });

    test("flags a folder or file that is camelCase, snake_case or PascalCase", () => {
        for (const path of [
            "apps/server/src/fooBar.ts",
            "apps/server/src/foo_bar.ts",
            "apps/server/src/FooBar.ts",
            "apps/server/src/webApp/route-map.ts",
            "apps/Server/src/index.ts",
            "docs/agents/Notes.md",
        ]) {
            expect(pathProblem(path), path).not.toBeNull();
        }
    });

    test("a test is <name>.test.ts or <name>.db.test.ts", () => {
        expect(pathProblem("apps/server/src/foo.unit.test.ts")).toContain(
            "<name>.test.ts",
        );
        expect(pathProblem("apps/server/src/foo.db.test.ts")).toBeNull();
        expect(pathProblem("apps/server/src/foo.test.ts")).toBeNull();
    });

    test("what follows the first dot is a known chain, not a free-form qualifier", () => {
        for (const path of [
            "apps/server/src/foo.Bar.ts",
            "apps/server/src/foo.bar.ts",
            "apps/server/src/foo.spec.ts",
            "apps/server/src/foo.db.ts",
            "apps/server/src/foo.test.TS",
            "apps/server/src/foo.snapshot.ts",
            "apps/server/src/foo.test.js.snap",
            "apps/server/src/foo.bar_baz.json",
        ]) {
            expect(pathProblem(path), path).not.toBeNull();
        }
        for (const path of [
            "apps/server/src/foo.ts",
            "apps/server/src/foo.test.ts",
            "apps/server/src/foo.db.test.ts",
            "apps/server/src/foo.d.ts",
            "apps/server/src/db/contract/foo.contract.ts",
            "apps/server/src/domain/__snapshots__/foo.test.ts.snap",
            "apps/server/src/mcp/tools-list.snapshot.json",
            "tsconfig.base.json",
            "apps/server/public/app/app.css",
        ]) {
            expect(pathProblem(path), path).toBeNull();
        }
    });

    test("a migration is <14 digits>_<snake_case>.sql", () => {
        expect(
            pathProblem("db/migrations/20261130120000_add_thing.sql"),
        ).toBeNull();
        for (const name of [
            "20261130_add_thing.sql",
            "20261130120000-add-thing.sql",
            "20261130120000_AddThing.sql",
            "add_thing.sql",
            "20261130120000_add_thing.txt",
        ]) {
            expect(pathProblem(`db/migrations/${name}`), name).not.toBeNull();
        }
    });

    test("a grandfathered path is not reported", () => {
        const [path] = Object.keys(GRANDFATHERED);
        expect(pathProblem(path!)).not.toBeNull();
        expect(namingViolations([path!])).toEqual([]);
    });
});

describe("the tracked tree", () => {
    test("every tracked path follows the naming convention", () => {
        const paths = trackedPaths();
        // A listing that came back nearly empty would pass for the wrong reason.
        expect(paths.length).toBeGreaterThan(500);
        expect(namingViolations(paths)).toEqual([]);
    });

    test("each grandfathered exception is a tracked path that still breaks the rule", () => {
        const tracked = new Set(trackedPaths());
        for (const [path, reason] of Object.entries(GRANDFATHERED)) {
            expect(tracked.has(path), `${path} is not tracked: drop it`).toBe(
                true,
            );
            expect(
                pathProblem(path),
                `${path} follows the convention: drop it`,
            ).not.toBeNull();
            expect(reason.length, `${path} needs a reason`).toBeGreaterThan(10);
        }
    });

    test("every well-known file name is still in use", () => {
        const names = new Set(trackedPaths().map((p) => p.split("/").pop()!));
        for (const name of WELL_KNOWN_FILES) {
            expect(names.has(name), `${name} is unused: drop it`).toBe(true);
        }
    });
});

describe("CONTRIBUTING.md", () => {
    test("has the Naming section with every rule of the convention", async () => {
        const text = await Bun.file(`${root}/CONTRIBUTING.md`).text();
        expect(text).toContain("\n## Naming\n");
        const section = text.split("\n## Naming\n")[1]!.split("\n## ")[0]!;
        for (const rule of [
            "kebab-case",
            "<name>.db.test.ts",
            "snake_case",
            "tests/<path>/test_<name>.py",
            "schemas.py",
            "<YYYYMMDDHHMMSS>_<verb>_<object>.sql",
            "`backfill`",
            "`is_`",
            "/api/v1/<domain>/<resources>",
            "<domain>_<verb>_<resource>",
            "`verb_noun`",
            "UPPER_SNAKE",
        ]) {
            expect(section, rule).toContain(rule);
        }
    });
});
