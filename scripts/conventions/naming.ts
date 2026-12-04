// File and folder naming: CONTRIBUTING.md "Naming" (the repo's one convention).
//
// `namingViolations` is the pure rule over a list of repo-relative paths;
// naming.test.ts runs it over every tracked path. Python and API rules join it
// when the api lands; the migration verb is migration-safety's.

/** kebab-case: lowercase letters and digits, single hyphens between words. */
const KEBAB = /^[a-z0-9]+(-[a-z0-9]+)*$/;
/** snake_case: the Python side (apps/api) names folders and files the PEP 8 way (I19). */
const SNAKE = /^[a-z0-9]+(_[a-z0-9]+)*$/;
/**
 * A Python file's stem: snake_case with at most one leading underscore (a private
 * module, PEP 8 and ruff's N rules allow it), or one of the two dunder names Python
 * itself looks for.
 */
const PY_STEM = /^(?:__init__|__main__|_?[a-z0-9]+(?:_[a-z0-9]+)*)$/;

const API = "apps/api/";
const API_PACKAGE = "apps/api/foodable_api/";
const API_TESTS = "apps/api/tests/";
const API_DOMAINS = `${API_PACKAGE}domains/`;

/**
 * The domains of the api (I2): `domains/<name>/` is one of these and nothing else.
 * `views` is no domain of data but the composite page reads of I8
 * (`/api/v1/views/...`), which call the other domains' routes.
 */
export const DOMAIN_NAMES = [
    "profile",
    "settings",
    "goals",
    "water",
    "weight",
    "rules",
    "household",
    "foods",
    "kitchen",
    "recipes",
    "nutrition",
    "notices",
    "agent",
    "flags",
    "views",
] as const;

/** What a domain package may hold (I2): the same five modules everywhere, plus jobs. */
export const DOMAIN_MODULES = [
    "__init__.py",
    "schemas.py",
    "service.py",
    "repository.py",
    "routes.py",
    "tools.py",
    "jobs.py",
] as const;

/**
 * Test folders that exercise the api from outside (HTTP, the recorded parity), so their
 * tests are of no one module. An explicit list: a new folder is not exempt.
 */
const BLACK_BOX_TEST_DIRS = ["mcp", "parity"] as const;
/** Test-only helpers: not tests, so not `test_<name>.py`. */
const TEST_HELPERS = new Set(["conftest.py", "__init__.py"]);

/**
 * What may follow the name's first dot besides a plain lowercase extension
 * (`.ts`, `.css`, `.json`): the chains the tree really uses. A new qualifier
 * is a decision, so it is added here, not invented per file.
 */
const KNOWN_CHAINS = [
    ".test.ts",
    ".db.test.ts",
    ".d.ts",
    ".test.ts.snap",
    ".contract.ts",
    ".snapshot.json",
    ".base.json",
];

const EXTENSION_CHAIN = new RegExp(
    `^(?:[a-z0-9]+|${KNOWN_CHAINS.map((c) => c.slice(1).replace(/\./g, "\\.")).join("|")})$`,
);

/**
 * Well-known files keep their names: tools, hosts and readers look for exactly
 * these. (`Dockerfile.*` is matched separately.)
 */
export const WELL_KNOWN_FILES: ReadonlySet<string> = new Set([
    "README.md",
    "CLAUDE.md",
    "AGENTS.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "SECURITY_MODEL.md",
    "SKILL.md",
    "LICENSE",
    "OFL.txt",
    "Dockerfile",
    "Caddyfile",
    "CODEOWNERS",
    "pull_request_template.md",
]);

/** Folders whose names a tool dictates. */
export const WELL_KNOWN_DIRS: ReadonlySet<string> = new Set([
    "__fixtures__",
    "__snapshots__",
    "ISSUE_TEMPLATE",
]);

/**
 * Paths already on main that break the convention. Files on main keep their
 * names, so each is listed here with its reason; naming.test.ts fails when one
 * stops existing or stops breaking the rule, so the list cannot go stale.
 */
export const GRANDFATHERED: Readonly<Record<string, string>> = {
    "packages/widgets/STYLE_GUIDE.md":
        "the widget style guide, named in CLAUDE.md and the widgets doc; moves with the widgets",
    "apps/server/src/db/foods.barcode-name.test.ts":
        "tests named by a qualifier",
    "apps/server/src/db/foods.batch.test.ts": "tests named by a qualifier",
    "apps/server/src/db/foods.guard.test.ts": "tests named by a qualifier",
    "apps/server/src/db/foods.merge.test.ts": "tests named by a qualifier",
    "apps/server/src/db/foods.plurals.test.ts": "tests named by a qualifier",
    "apps/server/src/db/foods.quality.test.ts": "tests named by a qualifier",
    "apps/server/src/db/foods.satfat.test.ts": "tests named by a qualifier",
    "apps/server/src/db/foods.schedule.test.ts": "tests named by a qualifier",
    "apps/server/src/db/foods.serving.test.ts": "tests named by a qualifier",
    "apps/server/src/db/grocery-stores.contract.test.ts":
        "tests named by a qualifier",
    "apps/server/src/db/grocery.contract.test.ts": "tests named by a qualifier",
    "apps/server/src/db/household-stores.contract.test.ts":
        "tests named by a qualifier",
    "apps/server/src/db/plans.contract.test.ts": "tests named by a qualifier",
    "apps/server/src/mcp.format.test.ts": "tests named by a qualifier",
    "apps/server/src/mcp/tools/recipes.kill-switch.test.ts":
        "tests named by a qualifier",
};

const MIGRATION = /^db\/migrations\/\d{14}_[a-z0-9]+(_[a-z0-9]+)*\.sql$/;

/** One problem per path that breaks the naming convention; empty when none. */
export function namingViolations(paths: readonly string[]): string[] {
    const problems: string[] = [];
    for (const path of paths) {
        if (GRANDFATHERED[path] !== undefined) continue;
        const problem =
            pathProblem(path) ?? pythonTestMirrorProblem(path, paths);
        if (problem) problems.push(`${path}: ${problem}`);
    }
    return problems;
}

/**
 * A Python test is `tests/<path>/test_<name>.py` and tests the module
 * `foodable_api/<path>/<name>.py` (tests/core/test_errors.py tests core/errors.py,
 * tests/test_main.py tests main.py), or the private `<path>/_<name>.py`, so the module
 * must exist. The black-box suites
 * (BLACK_BOX_TEST_DIRS) and the recorded data are exempt. Needs the whole list, so it
 * is not part of `pathProblem`.
 */
function pythonTestMirrorProblem(
    path: string,
    paths: readonly string[],
): string | null {
    if (!path.startsWith(API_TESTS) || !path.endsWith(".py")) return null;
    if (isRecorded(path)) return null;
    const rel = path.slice(API_TESTS.length);
    if (rel.startsWith("support/")) return null;
    const file = rel.split("/").pop()!;
    if (TEST_HELPERS.has(file)) return null;
    if (BLACK_BOX_TEST_DIRS.some((d) => rel.startsWith(`${d}/`))) return null;
    const name = /^test_(.+)\.py$/.exec(file)?.[1];
    // A misnamed test is reported by `pythonProblem`, once.
    if (name === undefined) return null;
    const dir = rel.includes("/") ? rel.slice(0, rel.lastIndexOf("/") + 1) : "";
    const module = `${API_PACKAGE}${dir}${name}.py`;
    const privateModule = `${API_PACKAGE}${dir}_${name}.py`;
    return paths.includes(module) || paths.includes(privateModule)
        ? null
        : `${file} tests ${module}, which does not exist (a test lives in tests/<path>/test_<name>.py and tests <path>/<name>.py or <path>/_<name>.py of the package)`;
}

/** Why `path` breaks the convention, or null. Ignores GRANDFATHERED. */
/**
 * Recorded parity data: file names mirror what was recorded (tool names, URL
 * paths, viewer ids, OFF barcodes), so they cannot follow a naming rule. The
 * api's copy of TS's tools/list snapshot keeps TS's file name (Q50).
 */
export const RECORDED_PREFIXES = [
    "apps/api/tests/parity/goldens/",
    "apps/api/tests/fixtures/",
    "apps/api/tests/snapshots/",
    "apps/server/tests/parity/pages/",
] as const;

function isRecorded(path: string): boolean {
    return RECORDED_PREFIXES.some((prefix) => path.startsWith(prefix));
}

export function pathProblem(path: string): string | null {
    if (isRecorded(path)) return null;
    if (path.startsWith("db/migrations/")) {
        return MIGRATION.test(path)
            ? null
            : "a migration is db/migrations/<14 digits>_<snake_case>.sql";
    }
    const python = path.startsWith(API);
    if (python) {
        const pyProblem = pythonProblem(path);
        if (pyProblem) return pyProblem;
    }
    const segments = path.split("/");
    const name = python ? SNAKE : KEBAB;
    const style = python ? "snake_case" : "kebab-case";
    const file = segments[segments.length - 1]!;
    for (const dir of segments.slice(0, -1)) {
        // Dot folders (.github, .claude, …) are named by their tools.
        if (dir.startsWith(".") || WELL_KNOWN_DIRS.has(dir)) continue;
        if (!name.test(dir)) return `folder "${dir}" is not ${style}`;
    }
    // Dotfiles (.gitignore, .env.example, .oxlintrc.json) are named by their tools.
    if (file.startsWith(".")) return null;
    if (WELL_KNOWN_FILES.has(file) || /^Dockerfile\./.test(file)) return null;

    // The name is everything before the first dot; the rest is the extension
    // chain (`.db.test.ts`, `.d.ts`, `.test.ts.snap`).
    const stem = file.split(".")[0]!;
    const stemOk = python && file.endsWith(".py") ? PY_STEM : name;
    if (!stemOk.test(stem)) return `file "${file}" is not ${style}`;

    const test = /^(.*)\.test\.ts$/.exec(file)?.[1];
    if (test !== undefined && !/^[a-z0-9-]+(\.db)?$/.test(test)) {
        return `test "${file}" is not <name>.test.ts or <name>.db.test.ts`;
    }

    // A name with no dot (a folder-like symlink such as `skills`) has no chain.
    const chain = file.slice(stem.length + 1);
    if (file !== stem && !EXTENSION_CHAIN.test(chain)) {
        return `file "${file}" has an unknown suffix ".${chain}": allowed are a plain lowercase extension or ${KNOWN_CHAINS.join(", ")}`;
    }
    return null;
}

/** The api's own rules (I2, I19): the test file name and the domain package's shape. */
function pythonProblem(path: string): string | null {
    if (path.startsWith(API_TESTS) && path.endsWith(".py")) {
        const rel = path.slice(API_TESTS.length);
        const file = rel.split("/").pop()!;
        const helper = TEST_HELPERS.has(file) || rel.startsWith("support/");
        if (!helper && !/^test_[a-z0-9]+(_[a-z0-9]+)*\.py$/.test(file)) {
            return `test "${file}" is not test_<name>.py`;
        }
    }
    if (path.startsWith(API_DOMAINS)) {
        const parts = path.slice(API_DOMAINS.length).split("/");
        if (parts.length === 1) {
            return parts[0] === "__init__.py"
                ? null
                : `"${parts[0]}" is directly in domains/: a domain is domains/<name>/`;
        }
        const [domain, ...rest] = parts;
        if (!(DOMAIN_NAMES as readonly string[]).includes(domain!)) {
            return `"${domain}" is not a domain of the api: ${DOMAIN_NAMES.join(", ")}`;
        }
        if (
            rest.length !== 1 ||
            !(DOMAIN_MODULES as readonly string[]).includes(rest[0]!)
        ) {
            return `a domain package holds only ${DOMAIN_MODULES.filter((m) => m !== "__init__.py").join(", ")}`;
        }
    }
    return null;
}
