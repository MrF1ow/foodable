import { describe, expect, test } from "bun:test";
import {
    GRANDFATHERED,
    namingViolations,
    pathProblem,
    WELL_KNOWN_FILES,
} from "./naming.ts";

const root = `${import.meta.dir}/../..`;

function trackedPaths(): string[] {
    const proc = Bun.spawnSync(["git", "ls-files"], {
        cwd: root,
        stdout: "pipe",
        stderr: "pipe",
    });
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
        // Files the repo does not have yet (the api and deploy phases add them).
        const later = new Set(["Caddyfile"]);
        for (const name of WELL_KNOWN_FILES) {
            if (later.has(name)) continue;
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
