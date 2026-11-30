// File and folder naming: CONTRIBUTING.md "Naming" (the repo's one convention).
//
// `namingViolations` is the pure rule over a list of repo-relative paths;
// naming.test.ts runs it over every tracked path. Python and API rules join it
// when the api lands; the migration verb is migration-safety's.

/** kebab-case: lowercase letters and digits, single hyphens between words. */
const KEBAB = /^[a-z0-9]+(-[a-z0-9]+)*$/;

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
    "apps/server/public/widgets/STYLE_GUIDE.md":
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
        const problem = pathProblem(path);
        if (problem) problems.push(`${path}: ${problem}`);
    }
    return problems;
}

/** Why `path` breaks the convention, or null. Ignores GRANDFATHERED. */
export function pathProblem(path: string): string | null {
    if (path.startsWith("db/migrations/")) {
        return MIGRATION.test(path)
            ? null
            : "a migration is db/migrations/<14 digits>_<snake_case>.sql";
    }
    const segments = path.split("/");
    const file = segments[segments.length - 1]!;
    for (const dir of segments.slice(0, -1)) {
        // Dot folders (.github, .claude, …) are named by their tools.
        if (dir.startsWith(".") || WELL_KNOWN_DIRS.has(dir)) continue;
        if (!KEBAB.test(dir)) return `folder "${dir}" is not kebab-case`;
    }
    // Dotfiles (.gitignore, .env.example, .oxlintrc.json) are named by their tools.
    if (file.startsWith(".")) return null;
    if (WELL_KNOWN_FILES.has(file) || /^Dockerfile\./.test(file)) return null;

    // The name is everything before the first dot; the rest is the extension
    // chain (`.db.test.ts`, `.d.ts`, `.test.ts.snap`).
    const stem = file.split(".")[0]!;
    if (!KEBAB.test(stem)) return `file "${file}" is not kebab-case`;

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
