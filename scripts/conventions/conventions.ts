export const TYPES = [
    "feat",
    "fix",
    "refactor",
    "perf",
    "docs",
    "test",
    "ci",
    "build",
    "chore",
    "revert",
] as const;

export const SCOPES = [
    "nutrition",
    "fridge",
    "grocery",
    "recipes",
    "settings",
    "foods",
    "household",
    "mcp",
    "widgets",
    "web",
    "auth",
    "db",
    "import",
    "export",
    "brand",
    "deps",
    "repo",
] as const;

export const PR_SECTIONS = [
    "Summary",
    "Blast radius",
    "Changes",
    "Migrations",
    "Contracts",
    "Testing",
    "Links",
] as const;

/**
 * The MCP tool list snapshot: a change to it is a contract change (the Contracts
 * section of a PR must say so) and a high-blast file. scripts/conventions/
 * monorepo.test.ts fails when this path stops naming a file, so a move of the
 * app cannot leave the rule watching nothing.
 */
export const MCP_SNAPSHOT = "apps/api/tests/snapshots/tools-list.snapshot.json";

export const GRANDFATHERED_BRANCHES = [
    "usability/",
    "spike/",
    "cursor/",
] as const;

// Files the policy workflow (.github/workflows/policy.yml) runs from main,
// never from the pull request: a prefix matches everything below it, a name
// matches itself and anything that starts with it. A PR that edits one is still
// judged by main's copy; the edit takes effect once it merges. The skills are
// here because the skill-drift check reads their `watches:` from main.
export const POLICY_PATHS = [
    "scripts/conventions/",
    "scripts/migration-safety",
    "scripts/data-api-grants.ts",
    ".github/agent-context-budget.json",
    ".github/workflows/policy.yml",
    ".claude/skills/",
] as const;

export function isPolicyPath(path: string): boolean {
    return POLICY_PATHS.some((prefix) => path.startsWith(prefix));
}

// Files that define checks which run from the pull request itself (the `check`
// job, the linter, the dependency pins), unlike POLICY_PATHS, which run from
// main. A PR that edits one changes the checks that judge it, so the policy
// check names them for the reviewer. policy.yml is not here: it is in
// POLICY_PATHS and runs from main.
const PR_CONTROLLED_CHECK_PREFIXES = [
    ".github/workflows/",
    "scripts/check-changed.ts",
    "scripts/typecheck.ts",
    "scripts/test.ts",
    "scripts/lint-rules/",
    ".oxlintrc.json",
    "package.json",
    "apps/web/package.json",
] as const;

export function isPrControlledCheckPath(path: string): boolean {
    return (
        !isPolicyPath(path) &&
        PR_CONTROLLED_CHECK_PREFIXES.some((prefix) => path.startsWith(prefix))
    );
}

export type Level = "low" | "medium" | "high";
export type BlastLevel = Level;

export type Finding = { rule: string; message: string };

export type Classified = {
    level: Level;
    area: string;
    mapped: boolean;
};
type ClassifyResult = Classified;

// The checks that judge a PR are themselves PR-controlled (check-changed,
// typecheck, the linter and its rules, the agent settings and flow profile, the
// context budget, bunfig), so editing one is as risky as editing the policy.
const HIGH_EXACT = new Set([
    "package.json",
    "apps/web/package.json",
    "packages/tokens/package.json",
    "bunfig.toml",
    "apps/web/bunfig.toml",
    "scripts/check-changed.ts",
    "scripts/typecheck.ts",
    "scripts/test.ts",
    ".oxlintrc.json",
    ".claude/settings.json",
    ".flow/profile.yaml",
    ".github/agent-context-budget.json",
    "Dockerfile",
    "docker-compose.yml",
    ".github/CODEOWNERS",
    // The api's dependencies, its entry points and the contract package's manifest:
    // a change reaches every route and tool.
    "apps/api/pyproject.toml",
    "apps/api/uv.lock",
    "apps/api/foodable_api/main.py",
    "apps/api/foodable_api/serve.py",
    "packages/contract/package.json",
    "apps/web/src/view/lib/auth-context.ts",
    "apps/web/src/view/lib/auth.ts",
    "apps/web/src/web/middleware.ts",
    // The web's api client and the test fakes every test runs through (P15).
    "apps/web/src/web/api.ts",
    // Every route's unanswered api failure, and the OAuth paths handed to the api.
    "apps/web/src/web/api-failure.ts",
    "apps/web/src/web/api-handoff.ts",
    "apps/web/src/test-support/fake-api.ts",
    MCP_SNAPSHOT,
    "apps/web/src/view/lib/tz.ts",
    "apps/web/src/view/lib/csv.ts",
    "apps/web/src/view/lib/quantity.ts",
    "apps/web/src/view/lib/units.ts",
    "apps/web/src/index.ts",
    "packages/tokens/src/tokens.ts",
    "packages/tokens/src/brand.ts",
]);

const HIGH_PREFIXES = [
    "db/",
    // The deploy: the images, the proxy in front and the reference compose file.
    "deploy/",
    // Config, errors, db access, http and mcp: everything in the api rests on them.
    "apps/api/foodable_api/core/",
    ".github/workflows/",
    ".github/rulesets/",
    ".railway/",
    "scripts/conventions/",
    "scripts/migration-safety/",
    "scripts/migration-dryrun",
    "scripts/db-rehearse",
    "scripts/lint-rules/",
    "packages/widgets/src/shared/",
];

const MEDIUM_EXACT: Readonly<Record<string, string>> = {
    "apps/web/src/web/routes/nutrition.ts": "nutrition",
    "apps/web/src/web/routes/fridge.ts": "fridge",
    "apps/web/src/web/routes/grocery.ts": "grocery",
    "apps/web/src/copy/recipe-import.ts": "recipes",
    "apps/web/src/copy/social-readers.ts": "recipes",
    "apps/web/src/web/routes/recipes.ts": "recipes",
    "apps/web/src/web/truncate-toast-param.ts": "recipes",
    "apps/web/src/web/routes/share.ts": "recipes",
    "apps/web/src/web/routes/share-links.ts": "recipes",
    "apps/web/src/web/routes/share-links.test.ts": "recipes",
    "apps/web/src/web/routes/share-links-load.ts": "recipes",
    "apps/web/src/web/routes/share-links-load.test.ts": "recipes",
    "apps/web/src/web/routes/share-links-manage.ts": "recipes",
    "apps/web/src/web/routes/recipes-shared-import.ts": "recipes",
    "apps/web/src/web/pages/share-view.ts": "recipes",
    "apps/web/src/web/pages/share-view.test.ts": "recipes",
    "apps/web/src/web/share-import-prefill.ts": "recipes",
    "apps/web/src/web/manifest.ts": "web",
    "apps/web/src/web/components/share-arrived.ts": "web",
    "apps/web/src/web/routes/foods.ts": "foods",
    "apps/web/src/web/routes/settings.ts": "settings",
    "apps/web/src/web/settings-back.ts": "web",
    "apps/web/src/web/settings-back.test.ts": "web",
    "apps/web/src/web/route-map.ts": "web",
    "apps/web/src/web/route-map.test.ts": "web",
    "apps/web/src/web/legacy-redirects.ts": "web",
    "apps/web/src/web/route-links.test.ts": "web",
    "apps/web/src/web/routes/household.ts": "household",
    "apps/web/src/web/routes/usual-add.ts": "household",
    "apps/web/src/web/routes/household-places.ts": "household",
    "apps/web/src/web/routes/household-stores.ts": "household",
    "apps/web/src/copy/notices-inline-guard.test.ts": "web",
    "apps/web/src/web/usual-products-path.ts": "web",
    "apps/web/src/web/usual-products-path.test.ts": "web",
    "apps/web/src/web/initials.ts": "household",
    "apps/web/src/web/routes/avatars.ts": "household",
    "apps/web/src/web/shell.ts": "web",
    "apps/web/src/web/shell-v2.ts": "web",
    "apps/web/src/test-support/recipe-macros.ts": "recipes",
    "apps/web/src/web/form.ts": "web",
    "apps/web/src/web/loaders.ts": "web",
    "apps/web/src/web/gates.ts": "web",
    "apps/web/src/web/login.ts": "web",
    "apps/web/src/view/login.ts": "web",
    "apps/web/src/view/viewer-flags.ts": "web",
    "apps/web/src/view/view.test.ts": "web",
    "apps/web/src/web/household-api.ts": "household",
    "apps/web/src/web/settings-api.ts": "settings",
    "apps/web/src/web/views-api.ts": "settings",
    "apps/web/src/view/profile.ts": "settings",
    // The Kitchen pages' api helpers and row mappers (P16): fridge, groceries,
    // stores, places, usuals and Saved all read through them.
    "apps/web/src/web/kitchen-api.ts": "web",
    "apps/web/src/view/kitchen.ts": "web",
    // The recipe pages' row mappers and loaders (P17).
    "apps/web/src/view/recipes.ts": "web",
    "apps/web/src/web/loaders-recipes.ts": "web",
    "apps/web/src/web/pages/v2/settings-flags.ts": "settings",
    "apps/web/src/web/loaders-today.ts": "web",
    "apps/web/src/web/loaders-plan.ts": "web",
    "apps/web/src/web/loaders-today.test.ts": "web",
    "apps/web/src/web/display-quantity.ts": "web",
    "apps/web/src/web/pages/v2/settings-household-invites.ts": "web",
    "apps/web/src/web/routes/notices.ts": "web",
    "apps/web/src/web/attention.ts": "web",
    "apps/web/src/web/routes/notifications.ts": "web",
    "apps/web/src/web/pages/v2/notifications.ts": "web",
    "apps/web/src/web/pages/v2/notifications.test.ts": "web",
    "apps/web/src/web/routes/dev-gallery.ts": "web",
    "apps/web/src/web/routes/log.ts": "nutrition",
    "apps/web/src/web/routes/log-relog.ts": "nutrition",
    "apps/web/src/web/pages/v2/log-sheet.ts": "web",
    "apps/web/src/web/pages/v2/log-sheet.test.ts": "web",
    "apps/web/src/web/pages/v2/scanner-sheet.ts": "web",
    "apps/web/src/web/pages/v2/scanner-sheet.test.ts": "web",
    "apps/web/src/web/client/v2/scanner.js": "web",
    "apps/web/src/web/client/v2/scanner-pick.js": "web",
    "apps/web/src/web/client/v2/scanner.test.ts": "web",
    "apps/web/src/web/client/v2/scanner-zxing-entry.js": "web",
    "apps/web/public/app/v2/scanner.css": "web",
    "apps/web/src/web/pages/v2/recipes-page-compare.ts": "web",
    "apps/web/src/web/pages/v2/amount-text.ts": "web",
    "apps/web/src/web/pages/v2/recipes-page-compare.test.ts": "web",
    "apps/web/src/web/pages/v2/recipes-page-cook.ts": "web",
    "apps/web/src/web/pages/v2/recipes-page-cook.test.ts": "web",
    "apps/web/src/web/pages/v2/recipes-page-mentions.ts": "web",
    "apps/web/src/web/pages/v2/recipes-page-ingredients.ts": "web",
    "apps/web/src/web/pages/v2/recipes-page-ingredients.test.ts": "web",
    "apps/web/src/web/pages/v2/gate.ts": "web",
    "apps/web/src/web/pages/v2/share-sheet.ts": "web",
    "apps/web/src/web/pages/v2/share-sheet.test.ts": "web",
    "apps/web/src/web/client/v2/cook-sheet.js": "web",
    "apps/web/src/web/client/v2/cook-sheet.test.ts": "web",
    "apps/web/src/web/pages/v2/recipes-favourite.ts": "web",
    "apps/web/src/web/pages/v2/recipes-plan.ts": "web",
    "apps/web/src/web/pages/v2/recipes-plan.test.ts": "web",
    "apps/web/src/web/pages/v2/recipes-list.ts": "web",
    "apps/web/src/web/pages/v2/recipes-list.test.ts": "web",
    "apps/web/src/web/pages/v2/trends.ts": "web",
    "apps/web/src/web/pages/v2/trends.test.ts": "web",
    "apps/web/src/web/pages/v2/today.ts": "web",
    "apps/web/src/web/pages/v2/today.test.ts": "web",
    "apps/web/src/web/pages/v2/expiry-format.ts": "web",
    "apps/web/src/web/pages/v2/expiry-format.test.ts": "web",
    "apps/web/src/web/pages/v2/today-edit-sheet.ts": "web",
    "apps/web/src/web/components/v2/menu.ts": "web",
    "apps/web/src/web/components/v2/menu.test.ts": "web",
    "apps/web/src/web/routes/today-meals.ts": "web",
    "apps/web/src/web/routes/today-again.ts": "web",
    "apps/web/src/web/client/v2/today.js": "web",
    "apps/web/src/web/client/v2/today.test.ts": "web",
    "apps/web/public/app/v2/today.css": "web",
    "apps/web/src/web/pages/v2/settings-shared.ts": "settings",
    "apps/web/src/web/pages/v2/settings-home.ts": "settings",
    "apps/web/src/web/pages/v2/settings-home.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-account.ts": "settings",
    "apps/web/src/web/pages/v2/settings-account.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-account-timezone.ts": "settings",
    "apps/web/src/web/pages/v2/settings-account-timezone.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-help.ts": "settings",
    "apps/web/src/web/pages/v2/settings-help.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-household.ts": "settings",
    "apps/web/src/web/pages/v2/settings-household.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-household-shared-links.ts": "settings",
    "apps/web/src/web/pages/v2/settings-household-shared-links.test.ts":
        "settings",
    "apps/web/src/web/pages/v2/settings-household-token.ts": "settings",
    "apps/web/src/web/pages/v2/settings-household-token.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-household-dates.ts": "settings",
    "apps/web/src/web/pages/v2/settings-household-dates.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-household-add-member.ts": "settings",
    "apps/web/src/web/pages/v2/settings-household-add-member.test.ts":
        "settings",
    "apps/web/src/web/pages/v2/settings-household-layout.ts": "settings",
    "apps/web/src/web/pages/v2/settings-household-layout.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-units.ts": "settings",
    "apps/web/src/web/pages/v2/settings-units.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-nutrients.ts": "settings",
    "apps/web/src/web/pages/v2/settings-nutrients.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-restock.ts": "settings",
    "apps/web/src/web/pages/v2/settings-restock.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-readers.ts": "settings",
    "apps/web/src/web/pages/v2/settings-readers.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-notifications.ts": "settings",
    "apps/web/src/web/pages/v2/settings-notifications.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-duplicates.ts": "household",
    "apps/web/src/web/pages/v2/settings-duplicates.test.ts": "household",
    "apps/web/src/web/pages/v2/settings-places.ts": "settings",
    "apps/web/src/web/pages/v2/settings-stores.ts": "settings",
    "apps/web/src/web/pages/v2/settings-stores.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-stores-detail.ts": "settings",
    "apps/web/src/web/pages/v2/settings-stores-detail.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-member.ts": "settings",
    "apps/web/src/web/pages/v2/settings-member.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-goals.ts": "settings",
    "apps/web/src/web/pages/v2/settings-goals.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-goals-form.ts": "settings",
    "apps/web/src/web/pages/v2/settings-goals-form.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-goals-label.ts": "settings",
    "apps/web/src/web/pages/v2/settings-goals-label.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-saved.ts": "settings",
    "apps/web/src/web/pages/v2/settings-saved.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-ai.ts": "settings",
    "apps/web/src/web/pages/v2/settings-ai.test.ts": "settings",
    "apps/web/src/web/pages/v2/settings-score.ts": "settings",
    "apps/web/src/web/pages/v2/settings-score.test.ts": "settings",
    "apps/web/src/web/client/v2/autosave.js": "web",
    "apps/web/src/web/client/v2/share-link.js": "web",
    "apps/web/src/web/client/v2/share-link.test.ts": "web",
    "apps/web/src/web/client/v2/copy-address.js": "web",
    "apps/web/src/web/client/v2/copy-address.test.ts": "web",
    "apps/web/src/web/client/v2/copy-yesterday.js": "web",
    "apps/web/src/web/client/v2/copy-yesterday.test.ts": "web",
    "apps/web/public/app/v2/settings.css": "web",
    "apps/web/public/app/v2/stores.css": "web",
    "apps/web/src/web/client/v2/stores.js": "web",
    "apps/web/src/web/client/v2/stores.test.ts": "web",
    "apps/web/src/web/routes/trends.ts": "web",
    "apps/web/src/web/client/v2/trends.js": "web",
    "apps/web/src/web/client/v2/trends.test.ts": "web",
    "apps/web/public/app/v2/trends.css": "web",
    "apps/web/src/web/pages/v2/recipes-page.ts": "web",
    "apps/web/src/web/pages/v2/recipes-page.test.ts": "web",
    "apps/web/src/web/pages/v2/kitchen-head.ts": "web",
    "apps/web/src/web/pages/v2/kitchen-fridge.ts": "fridge",
    "apps/web/src/web/pages/v2/kitchen-fridge.test.ts": "fridge",
    "apps/web/src/web/pages/v2/kitchen-groceries.ts": "grocery",
    "apps/web/src/web/pages/v2/kitchen-groceries.test.ts": "grocery",
    "apps/web/src/web/pages/v2/kitchen-usuals.ts": "web",
    "apps/web/src/web/pages/v2/kitchen-usuals-add.ts": "web",
    "apps/web/src/web/pages/v2/kitchen-usuals.test.ts": "web",
    // Select several rows, act once: the bulk twins of the single-row actions.
    "apps/web/src/web/routes/bulk.ts": "web",
    "apps/web/src/web/pages/v2/select-mode.ts": "web",
    "apps/web/src/web/client/v2/kitchen.js": "web",
    "apps/web/public/app/v2/kitchen.css": "web",
    "apps/web/public/app/v2/recipes.css": "web",
    "apps/web/public/app/v2/share.css": "web",
    "apps/web/public/app/v2/share-links.css": "web",
    "apps/web/src/web/client/v2/log-sheet.js": "web",
    "apps/web/src/web/client/v2/log-sheet.test.ts": "web",
    "apps/web/src/web/client/v2/recipes.js": "web",
    "apps/web/public/app/v2/log-sheet.css": "web",
    "apps/web/public/app/v2/product.css": "web",
    "apps/web/src/web/pages/v2/product.ts": "web",
    "apps/web/src/web/pages/v2/product.test.ts": "web",
    "apps/web/src/web/pages/v2/product-score.ts": "web",
    "apps/web/src/web/pages/v2/product-score.test.ts": "web",
    "apps/web/src/web/pages/v2/product-nutrition.ts": "web",
    "apps/web/src/web/pages/v2/format-barcode-display.ts": "web",
    "apps/web/src/web/pages/v2/format-barcode-display.test.ts": "web",
    "apps/web/src/web/pages/dev-gallery.ts": "web",
    "apps/web/src/html.ts": "platform",
    "apps/web/src/client-ip.ts": "platform",
    "apps/web/src/cloudflare-ips.ts": "platform",
    "apps/web/src/client-ip.test.ts": "platform",
    "apps/web/src/net.ts": "platform",
    "apps/web/src/test-support/flag-harness.ts": "platform",
    "apps/web/src/test-support/chrome-flags.ts": "web",
    "apps/web/src/web/gated.ts": "web",
    "apps/web/src/routes.ts": "platform",
    "apps/web/src/widgets.ts": "platform",
    // The app's stylesheet and script assembly, split out of widgets.ts.
    "apps/web/src/web/assets.ts": "web",
    "bun.lock": "deps",
    "flags/rollout.yml": "platform",
    "scripts/flags-apply.ts": "platform",
    // The clock TypeScript tells while the api's tests record its answers.
    "apps/api/tests/support/ts_clock.ts": "mcp",
};

const MEDIUM_PREFIXES: Readonly<Array<{ prefix: string; area: string }>> = [
    // The recipe pages, captions and posts the api's import tests read too.
    { prefix: "apps/web/src/view/lib/fixtures/", area: "recipes" },
    { prefix: "apps/web/src/view/lib/__fixtures__/off/", area: "foods" },
    { prefix: "apps/web/src/view/lib/__snapshots__/", area: "foods" },
    // The pure helpers the pages render with (P18 moved them out of the TS server).
    { prefix: "apps/web/src/view/lib/", area: "web" },
    // The web's db tests' harness: a real api on a throwaway database.
    { prefix: "apps/web/tests/support/", area: "web" },
    // The parity baseline: what today's server does, recorded for the Python
    // api to match. A change to a golden is a change to the contract.
    { prefix: "apps/api/tests/parity/", area: "mcp" },
    { prefix: "apps/api/tests/fixtures/", area: "mcp" },
    { prefix: "apps/web/tests/parity/pages/", area: "web" },
    { prefix: "apps/web/tests/parity/", area: "mcp" },
    { prefix: "apps/web/public/app/", area: "web" },
    { prefix: "apps/web/src/web/components/", area: "web" },
    { prefix: "apps/web/src/web/client/", area: "web" },
    { prefix: "apps/web/src/copy/", area: "web" },
    { prefix: "apps/web/public/brand/", area: "brand" },
    { prefix: "packages/widgets/src/templates/v2/", area: "widgets" },
    // The widget build (and its manifest) the TS server and the api both serve from.
    { prefix: "packages/widgets/", area: "widgets" },
    // The api's tools/list snapshot (MCP_SNAPSHOT is high on its own).
    { prefix: "apps/api/tests/snapshots/", area: "mcp" },
    // The api outside core/ (registry, version, openapi, and the domains to come)
    // and the contract generated from it.
    { prefix: "apps/api/foodable_api/", area: "platform" },
    { prefix: "packages/contract/", area: "platform" },
];

const LOW_REPO_EXACT = new Set([
    "README.md",
    "LICENSE",
    ".gitignore",
    ".dockerignore",
    ".env.example",
    "tsconfig.json",
    "tsconfig.base.json",
    "apps/api/.python-version",
    "apps/web/tsconfig.json",
    "packages/tokens/tsconfig.json",
    "packages/tokens/gen-tokens.ts",
    "packages/tokens/gen-icons.ts",
    "packages/tokens/src/outputs.ts",
    "apps/web/public/favicon.ico",
    "apps/web/public/apple-touch-icon.png",
    "apps/web/public/icon-192.png",
    "apps/web/public/icon-512.png",
    "apps/web/public/icon-maskable-512.png",
    "apps/web/public/robots.txt",
]);

const LOW_REPO_PREFIXES = [
    ".github/",
    ".claude/",
    ".agents/",
    ".flow/",
    "scripts/",
    "apps/web/scripts/",
    ".cursor/",
    "apps/web/public/fonts/",
    "design/",
];

const BLAST_RANK: Record<BlastLevel, number> = {
    low: 0,
    medium: 1,
    high: 2,
};

function maxLevel(a: BlastLevel, b: BlastLevel): BlastLevel {
    return BLAST_RANK[a] >= BLAST_RANK[b] ? a : b;
}

function matchesPrefix(path: string, prefix: string): boolean {
    return path === prefix || path.startsWith(prefix);
}

export function classifyPath(path: string): ClassifyResult {
    if (HIGH_EXACT.has(path)) {
        return { level: "high", area: "high", mapped: true };
    }
    for (const prefix of HIGH_PREFIXES) {
        if (matchesPrefix(path, prefix)) {
            return { level: "high", area: "high", mapped: true };
        }
    }
    if (path.endsWith(".test.ts") || /^apps\/api\/tests\/.+\.py$/.test(path)) {
        return { level: "low", area: "test", mapped: true };
    }
    if (path.endsWith(".md") || path.startsWith("docs/")) {
        return { level: "low", area: "docs", mapped: true };
    }
    const mediumExact = MEDIUM_EXACT[path];
    if (mediumExact) {
        return { level: "medium", area: mediumExact, mapped: true };
    }
    for (const { prefix, area } of MEDIUM_PREFIXES) {
        if (path.startsWith(prefix)) {
            return { level: "medium", area, mapped: true };
        }
    }
    if (LOW_REPO_EXACT.has(path)) {
        return { level: "low", area: "repo", mapped: true };
    }
    for (const prefix of LOW_REPO_PREFIXES) {
        if (path.startsWith(prefix)) {
            return { level: "low", area: "repo", mapped: true };
        }
    }
    return { level: "high", area: "unmapped", mapped: false };
}

export function blastFloor(paths: string[]): {
    level: BlastLevel;
    areas: string[];
    highPaths: string[];
} {
    if (paths.length === 0) {
        return { level: "low", areas: [], highPaths: [] };
    }

    const areaSet = new Set<string>();
    const highPaths: string[] = [];
    let level: BlastLevel = "low";

    for (const path of paths) {
        const c = classifyPath(path);
        if (!c.mapped || c.level === "high") {
            level = "high";
            highPaths.push(path);
            continue;
        }
        if (c.level === "medium") {
            areaSet.add(c.area);
            if (level === "low") {
                level = "medium";
            }
        }
    }

    const areas = [...areaSet].sort();
    if (level !== "high" && areas.length >= 2) {
        level = "high";
    }

    return { level, areas, highPaths };
}

type ParsedTitle = {
    type: string;
    scope: string;
    breaking: boolean;
    subject: string;
};

function parseConventionalTitle(
    title: string,
): ParsedTitle | { error: string } {
    const match = /^([a-z]+)\(([a-z]+)\)(!?):\s+(.+)$/.exec(title);
    if (!match) {
        return { error: `Invalid title: ${title}` };
    }
    // Every group is non-optional, so a match always fills all four.
    const [, type = "", scope = "", bang = "", subject = ""] = match;
    const breaking = bang === "!";

    if (!(TYPES as readonly string[]).includes(type)) {
        return { error: `Invalid title: ${title}` };
    }
    if (!(SCOPES as readonly string[]).includes(scope)) {
        return { error: `Invalid title: ${title}` };
    }
    if (subject.endsWith(".")) {
        return { error: `Invalid title: ${title}` };
    }
    const words = subject.split(/\s+/);
    for (const word of words) {
        if (word === "") continue;
        if (word === "CI") continue;
        if (word !== word.toLowerCase()) {
            return { error: `Invalid title: ${title}` };
        }
    }

    return { type, scope, breaking, subject };
}

const MAX_TITLE_LENGTH = 72;

/**
 * `maxLength` is the title length limit. Dependabot titles are generated from
 * the dependency names and cannot be shortened, so `lintPr` lifts the limit
 * for that author only.
 */
export function parseTitle(
    title: string,
    opts: { maxLength?: number } = {},
): ParsedTitle | { error: string } {
    const maxLength = opts.maxLength ?? MAX_TITLE_LENGTH;
    const revertMatch = /^Revert "(.+)"$/.exec(title);
    if (revertMatch) {
        if (title.length > maxLength) {
            return { error: `Invalid title: ${title}` };
        }
        const inner = parseConventionalTitle(revertMatch[1] ?? "");
        if ("error" in inner) {
            return inner;
        }
        return inner;
    }

    if (title.length > maxLength) {
        return { error: `Invalid title: ${title}` };
    }
    return parseConventionalTitle(title);
}

export function checkBranch(name: string): Finding[] {
    if (
        name.startsWith("dependabot/") ||
        name.startsWith("revert-") ||
        name.startsWith("usability/") ||
        name.startsWith("spike/") ||
        name.startsWith("cursor/")
    ) {
        return [];
    }

    const slash = name.indexOf("/");
    if (slash === -1) {
        return [
            {
                rule: "branch",
                message: `Branch name must be type/scope-slug, got ${name}`,
            },
        ];
    }
    const type = name.slice(0, slash);
    const rest = name.slice(slash + 1);
    if (!(TYPES as readonly string[]).includes(type)) {
        return [
            {
                rule: "branch",
                message: `Branch type must be one of ${TYPES.join(", ")}, got ${type}`,
            },
        ];
    }
    let scope: string | null = null;
    let slug: string | null = null;
    for (const candidate of SCOPES) {
        const prefix = `${candidate}-`;
        if (rest === candidate) {
            scope = candidate;
            slug = "";
            break;
        }
        if (rest.startsWith(prefix)) {
            scope = candidate;
            slug = rest.slice(prefix.length);
            break;
        }
    }
    if (scope === null) {
        return [
            {
                rule: "branch",
                message: `Branch name must be type/scope-slug, got ${name}`,
            },
        ];
    }
    if (!slug || !/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(slug)) {
        return [
            {
                rule: "branch",
                message: `Branch slug must be [a-z0-9]+(-[a-z0-9]+)*, got ${slug ?? ""}`,
            },
        ];
    }
    return [];
}

export function parseBody(markdown: string): {
    sections: Record<string, string>;
    level: BlastLevel | null;
    rollback: string | null;
} {
    const sections: Record<string, string> = {};
    const lines = markdown.split("\n");
    let currentHeading: string | null = null;
    let currentLines: string[] = [];

    const flush = () => {
        if (currentHeading !== null) {
            sections[currentHeading] = currentLines.join("\n").trim();
        }
    };

    for (const line of lines) {
        const headingMatch = /^## (.+)$/.exec(line);
        if (headingMatch) {
            flush();
            currentHeading = headingMatch[1] ?? null;
            currentLines = [];
        } else if (currentHeading !== null) {
            currentLines.push(line);
        }
    }
    flush();

    let level: BlastLevel | null = null;
    const blast = sections["Blast radius"] ?? "";
    const levelMatch = /Level:\s*(low|medium|high)/.exec(blast);
    if (levelMatch) {
        level = levelMatch[1] as BlastLevel;
    }

    let rollback: string | null = null;
    for (const line of blast.split("\n")) {
        const trimmed = line.trim();
        if (trimmed === "Rollback: revert-safe") {
            rollback = "revert-safe";
        } else if (trimmed === "Rollback: needs a follow-up migration") {
            rollback = "needs a follow-up migration";
        } else if (trimmed === "Rollback: needs a data fix") {
            rollback = "needs a data fix";
        }
    }

    return { sections, level, rollback };
}

function sectionIsNone(text: string | undefined): boolean {
    if (text === undefined) return true;
    const t = text.trim();
    return t === "" || t.toLowerCase() === "none";
}

function hasMigrationContract(content: string): boolean {
    for (const line of content.split("\n")) {
        const m = /^--\s*foodable:contract\s+(.+)$/.exec(line.trim());
        if (m && (m[1] ?? "").trim().length > 0) {
            return true;
        }
    }
    return false;
}

export function lintPr(input: {
    title: string;
    branch: string;
    body: string;
    files: string[];
    author?: string;
    fileContents?: Record<string, string>;
}): {
    findings: Finding[];
    floor: BlastLevel;
    areas: string[];
    highPaths: string[];
    labels: string[];
} {
    const findings: Finding[] = [];
    const { level: floor, areas, highPaths } = blastFloor(input.files);
    const isDependabot = input.author === "dependabot[bot]";
    const parsed = parseTitle(
        input.title,
        isDependabot ? { maxLength: Infinity } : {},
    );

    if ("error" in parsed) {
        findings.push({ rule: "title", message: parsed.error });
    }

    findings.push(...checkBranch(input.branch));

    const { sections, level: declaredLevel, rollback } = parseBody(input.body);
    const hasMigrationFiles = input.files.some((f) =>
        f.startsWith("db/migrations/"),
    );
    const snapshotChanged = input.files.includes(MCP_SNAPSHOT);

    if (!isDependabot) {
        for (const heading of PR_SECTIONS) {
            if (!(heading in sections)) {
                findings.push({
                    rule: "body",
                    message: `Missing ## ${heading} section`,
                });
            }
        }
        const summary = sections["Summary"]?.trim() ?? "";
        if (!summary) {
            findings.push({
                rule: "body",
                message: "Summary section must not be empty",
            });
        }
        const testing = sections["Testing"]?.trim() ?? "";
        if (!testing) {
            findings.push({
                rule: "body",
                message: "Testing section must not be empty",
            });
        }
        if (declaredLevel === null) {
            findings.push({
                rule: "body",
                message:
                    "Blast radius must include Level: low, medium, or high",
            });
        }
        if (rollback === null) {
            findings.push({
                rule: "body",
                message:
                    "Blast radius must include Rollback: revert-safe, needs a follow-up migration, or needs a data fix",
            });
        }
        const migrations = sections["Migrations"];
        if (migrations !== undefined) {
            const mt = migrations.trim();
            if (mt === "") {
                findings.push({
                    rule: "body",
                    message: "Migrations section must not be empty",
                });
            } else if (hasMigrationFiles && mt.toLowerCase() === "none") {
                findings.push({
                    rule: "migrations",
                    message:
                        "Migrations section must describe changes when migration files are present",
                });
            }
        }

        const contracts = sections["Contracts"];
        const needsContracts =
            (!("error" in parsed) && parsed.breaking) || snapshotChanged;
        if (needsContracts && sectionIsNone(contracts)) {
            findings.push({
                rule: "contracts",
                message:
                    "Contracts section is required for breaking changes or tools-list snapshot updates",
            });
        }
    }

    if (
        declaredLevel !== null &&
        BLAST_RANK[declaredLevel] < BLAST_RANK[floor]
    ) {
        findings.push({
            rule: "blast",
            message: `Declared blast level ${declaredLevel} is below the floor ${floor}`,
        });
    }

    const labels: string[] = [];
    if (!("error" in parsed)) {
        labels.push(`type:${parsed.type}`);
        labels.push(`area:${parsed.scope}`);
    }
    for (const area of areas) {
        labels.push(`area:${area}`);
    }

    const blastLabelLevel = isDependabot
        ? floor
        : declaredLevel !== null
          ? maxLevel(declaredLevel, floor)
          : floor;
    labels.push(`blast:${blastLabelLevel}`);

    if (!("error" in parsed) && parsed.breaking) {
        labels.push("breaking");
    }
    if (hasMigrationFiles) {
        labels.push("migration");
    }
    if (input.fileContents) {
        for (const path of input.files) {
            if (!path.startsWith("db/migrations/")) continue;
            const content = input.fileContents[path];
            if (content && hasMigrationContract(content)) {
                labels.push("migration:contract");
                break;
            }
        }
    }
    if (isDependabot) {
        labels.push("dependencies");
    }

    const dedupedLabels = [...new Set(labels)];

    return {
        findings,
        floor,
        areas,
        highPaths,
        labels: dedupedLabels,
    };
}
