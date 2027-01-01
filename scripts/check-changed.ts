// Run the checks CI would run for the files you changed.
//
//   bun run check:changed [--base <ref>] [--list] [--all] [--json] [--paths a,b]
//                         [--only <ids>] [--skip <ids>]
//
//   --base <ref>  compare against <ref> (default origin/main)
//   --list        print the checks and exit without running them
//   --all         every check, ignoring what changed (CI's push to main lists
//                 the same commands in ci.yml instead of running this script)
//   --json        print the checks as a JSON array and exit (implies --list);
//                 for CI, which feeds each `cmd` to a step
//   --paths a,b   pretend exactly these paths changed (debugging the mapping)
//   --only <ids>  run only these checks of the ones selected (comma-separated
//                 ids: api-test, test, …); --skip <ids> drops them instead.
//                 CI runs the api tests in a job of their own this way.
//
// Changed paths = `git diff <base>...HEAD` (committed on this branch) ∪
// uncommitted changes ∪ untracked files. Every check runs even when an earlier
// one fails; the summary lists pass/fail per check and the exit code is
// non-zero if any failed.
//
// `changedChecks` is the pure seam: paths in, checks out. It never touches the
// disk or git; the CLI at the bottom supplies the file list and the import
// graph (`buildImportGraph`). Test selection is reverse-dependency: a changed
// file selects every test that imports it, directly or transitively. What
// imports cannot see (files read from disk, generated output, docs) is the rule
// table below, so extending it means editing data, not control flow.
//
// What this mirrors from .github/workflows/ci.yml: format, typecheck, tests, the
// api's lint and tests (`api:lint`, `api:test`), the contract check
// (`contract:check`) and the migrations job. It does not mirror the docker builds,
// CodeQL, dependency review, workflow lint or the policy checks (skill drift, agent
// context budget, conventions): those run only in CI.

export type Check = {
    /** Stable machine name: `format`, `typecheck`, `test`, … */
    id: string;
    /** One line for humans. */
    label: string;
    /** argv, run from the repo root. */
    cmd: string[];
};

export type ChangedChecksOptions = {
    /** Ref the migration-safety check compares against. Default `origin/main`. */
    base?: string;
    /** Return every check regardless of `paths`. */
    all?: boolean;
    /**
     * Every file that exists in the working tree (tracked or untracked). It
     * answers "does this changed file still exist" (a deleted file cannot be
     * formatted or run) and "which tests exist". Default: just `paths`, i.e.
     * the changed files exist and no other test is known.
     */
    files?: readonly string[];
    /**
     * The import graph: repo-relative file → the repo files it imports (static,
     * dynamic and re-exports; type-only imports are not runtime edges). Build it
     * with `buildImportGraph`. Default: empty, so only siblings and TEST_RULES
     * select tests.
     */
    imports?: Readonly<Record<string, readonly string[]>>;
};

export const DEFAULT_BASE = "origin/main";

// ---------------------------------------------------------------------------
// Rule table
// ---------------------------------------------------------------------------
//
// path → checks (an absent row means that check is not triggered):
//
//   format      every changed file that still exists (`bun fmt` skips ignored and
//               unknown files itself). The whole tree (`format:check`) when the
//               `[fmt]` config (bunfig.toml), package.json or bun.lock changes:
//               the rules or the Bun version moved, so untouched files can start
//               failing.
//   typecheck   any .ts/.tsx/.js/.mjs/.cjs/.json (dot-dirs excluded), tsconfig,
//               package.json, bun.lock.
//   test        one `bun run test <files>` (scripts/test.ts runs each file
//               from its own workspace) for the union of:
//                 - each changed *.test.ts;
//                 - every test that imports a changed file, directly or
//                   transitively (the `imports` graph), plus its sibling
//                   (foo.ts → foo.test.ts) for files the graph does not know;
//                 - the tests TEST_RULES name for it (things imports cannot
//                   see: assets read from disk, docs, generated files).
//               The whole suite (`bun run test`) instead when FULL_SUITE matches
//               a path; when a changed non-test file under apps/web/src,
//               apps/web/public or packages/tokens/src has no test mapped
//               to it (we cannot say what it affects); or when the selection is
//               more than FULL_SUITE_RATIO of all tests.
//               scripts/conventions/conventions.test.ts rides along on every
//               non-docs change: it fails on any tracked file that
//               conventions.ts does not map, and it takes milliseconds.
//               Docs-only changes run only the tests that read those docs.
//   api-lint    a .py file of apps/api, its pyproject.toml or uv.lock: ruff check,
//               ruff format --check and pyright strict (`bun run api:lint`).
//   api-test    anything of apps/api that is not a doc (the recorded goldens and
//               fixtures included), db/ (the runner and the row level security
//               tests read it) or the root package.json: pytest
//               (`bun run api:test`).
//   contract    what the contract is generated from (foodable_api/**.py,
//               pyproject.toml, uv.lock, the root package.json's contract:gen) or
//               is (packages/contract's openapi.json, schema.d.ts, package.json):
//               regenerate and fail on a diff (`bun run contract:check`).
//   migrations  db/migrations/ → migration-safety (vs the base) and
//               db:dryrun, plus the full suite (describeDb tests migrate
//               from db/). Other db/ files, the dry-run script and the Python
//               runner it applies them with (and the helper that starts it)
//               → db:dryrun.
//   lint        see lintCheck(): oxlint on the changed .ts/.tsx/.js/.mjs files,
//               or the whole tree when .oxlintrc.json, scripts/lint-rules/,
//               package.json or bun.lock (the oxlint pin) change.

/** A change under any of these can break any test: run the whole suite. */
const FULL_SUITE: RegExp[] = [
    /^scripts\/conventions\//,
    /^scripts\/test\.ts$/,
    // The root and every workspace's manifest, tsconfig and bunfig: scripts,
    // dependencies, preload and compiler options reach every test.
    /^(apps|packages)\/[^/]+\/(package\.json|tsconfig\.json|bunfig\.toml)$/,
    /^package\.json$/,
    /^bun\.lock$/,
    /^tsconfig[^/]*\.json$/,
    /^bunfig\.toml$/,
    /^packages\/widgets\/src\/shared\//,
    // Every describeDb test migrates its temp database from db/ (through
    // scripts/lib/pg/migrated.ts), and nothing imports a .sql file, so the import
    // graph cannot see these edges.
    /^db\/(migrations\/|bootstrap\.sql$)/,
];

/** `bun fmt`'s own inputs: a change re-judges every file, not only this one. */
const FORMAT_ALL_TRIGGERS: RegExp[] = [
    /^bunfig\.toml$/,
    /^\.editorconfig$/,
    /^package\.json$/,
    /^bun\.lock$/,
];

/** Selecting more than this share of the tests is just the full suite. */
const FULL_SUITE_RATIO = 0.6;
/** Below this many tests the ratio means nothing (tiny trees, unit tests). */
const FULL_SUITE_RATIO_MIN_TESTS = 20;

/**
 * Changed path → the existing tests (matched against `files`) that cover it
 * beyond what the import graph finds. A path may match several rows; they add
 * up. Rows apply to docs too, so a doc a test reads is never "docs only".
 * An `incidental` row names tests that merely scan the tree (they ride along
 * like conventions.test.ts): they run, but do not count as covering the file,
 * so a source file only they reach still falls back to the full suite.
 */
export const TEST_RULES: { when: RegExp; tests: RegExp; incidental?: true }[] =
    [
        // ---- docs and config that tests read from disk
        {
            when: /^CONTRIBUTING\.md$/,
            tests: /^scripts\/conventions\/conventions\.test\.ts$/,
        },
        {
            when: /^(CLAUDE\.md|AGENTS\.md|\.claude\/skills\/|\.agents\/skills)/,
            tests: /^scripts\/conventions\/skills\.test\.ts$/,
        },
        // naming.test.ts checks every tracked path, so any change can break it.
        {
            when: /./,
            tests: /^scripts\/conventions\/naming\.test\.ts$/,
            incidental: true,
        },
        // plan-ids.test.ts reads the prose of every scanned file, and
        // docs-claims.test.ts checks the docs against the code they describe.
        {
            when: /./,
            tests: /^scripts\/conventions\/(?:plan-ids|docs-claims)\.test\.ts$/,
            incidental: true,
        },
        // monorepo.test.ts reads the configs a move of the app can leave
        // pointing at nothing: the linter's overrides, .gitignore, the testing
        // skill's watches, each workspace's manifest,
        // tsconfig and bunfig. It also compares the uv version in ci.yml with the one in
        // deploy/Dockerfile.api (a Dependabot bump touches only one of them) and
        // scans every deploy/ file for wording.
        {
            when: /^(\.oxlintrc\.json|\.gitignore|\.github\/workflows\/ci\.yml|deploy\/.+|\.claude\/skills\/foodable-test\/SKILL\.md|(apps|packages)\/[^/]+\/(package\.json|tsconfig\.json|bunfig\.toml))$/,
            tests: /^scripts\/conventions\/monorepo\.test\.ts$/,
        },
        // docs-drift.test.ts reads docs/agents/app-styling.md, the shipped app CSS, .env.example
        // and the flag table.
        {
            when: /^(docs\/agents\/app-styling\.md|\.env\.example|apps\/web\/public\/app\/.+\.css|apps\/web\/src\/view\/lib\/flags\.ts)$/,
            tests: /^apps\/web\/src\/docs-drift\.test\.ts$/,
        },
        // railway-iac.test.ts evaluates deploy/railway/railway.ts with the pinned
        // railway package and compares it with the Dockerfiles and compose.yml,
        // and its variable lists with what the api's config.py and the web's
        // source read.
        {
            when: /^(deploy\/.+|package\.json|apps\/api\/foodable_api\/core\/config\.py|apps\/web\/src\/.+\.ts)$/,
            tests: /^scripts\/conventions\/railway-iac\.test\.ts$/,
        },
        // no-railway.test.ts scans every file under apps/ and packages/, and
        // deploy/compose.yml, for a Railway reference.
        {
            when: /^((apps|packages)\/.+|deploy\/compose\.yml)$/,
            tests: /^scripts\/conventions\/no-railway\.test\.ts$/,
            incidental: true,
        },
        // preview-diff.test.ts runs real git in a temporary repository and
        // builds shot folders in temporary directories.
        {
            when: /^apps\/web\/scripts\/preview-diff\.ts$/,
            tests: /^apps\/web\/scripts\/preview-diff\.test\.ts$/,
        },
        // The parity recordings and what they are made from. The tests read
        // the goldens, fixtures and call list from disk, and re-record from
        // seed.sql, which no import reaches.
        {
            when: /^(scripts\/parity\/|apps\/api\/tests\/(parity|fixtures)\/|apps\/web\/tests\/parity\/)/,
            tests: /^apps\/web\/tests\/parity\/.+\.test\.ts$/,
        },
        // The contract's schema test reads openapi.json. The score parity test
        // reads the app preview's source, to find the foods it draws.
        {
            when: /^packages\/contract\/openapi\.json$/,
            tests: /^packages\/contract\/src\/schema\.test\.ts$/,
        },
        {
            when: /^apps\/web\/scripts\/app-preview\.ts$/,
            tests: /^apps\/web\/tests\/parity\/product-score\.test\.ts$/,
        },
        // The Bun migrate runner's tests read every migration file and
        // bootstrap.sql from disk (no import reaches a .sql file).
        {
            when: /^db\/(migrations\/|bootstrap\.sql$)/,
            tests: /^scripts\/lib\/pg\/migrate(-python)?\.test\.ts$/,
        },
        // The web's pages render from the api: Today, Log, Trends, the
        // notices, the plan and every other page read its views and services,
        // so a change to the api's code or its dependencies runs the web tests
        // that drive the real api.
        // No import reaches across the languages, and which api module a page
        // reads is not worth keeping a map of: these 44 files took 6 minutes
        // on a laptop (2026-12-06), beside api:test's 13.
        {
            when: /^apps\/api\/(foodable_api\/.+\.py|pyproject\.toml|uv\.lock)$/,
            tests: /^apps\/web\/tests\/db\/.+\.db\.test\.ts$/,
        },
        // api-failure-log.test.ts reads the api's secret path prefixes
        // (core/log_paths.py) to hold the web's list (net.ts) in step.
        {
            when: /^apps\/api\/foodable_api\/core\/log_paths\.py$/,
            tests: /^apps\/web\/src\/web\/api-failure-log\.test\.ts$/,
        },
        // permissions.test.ts reads the api's role table from disk. No import
        // crosses from TypeScript to that Python module.
        {
            when: /^apps\/api\/foodable_api\/core\/permissions\.py$/,
            tests: /^apps\/web\/src\/view\/lib\/permissions\.test\.ts$/,
        },
        // flags.test.ts reads the api's flag registry from disk. No import
        // crosses from TypeScript to that Python module.
        {
            when: /^apps\/api\/foodable_api\/core\/flags\.py$/,
            tests: /^apps\/web\/src\/view\/lib\/flags\.test\.ts$/,
        },
        // no-raw-role-check.test.ts reads the lint rule's message, which names
        // the permissions module to use.
        {
            when: /^scripts\/lint-rules\/rules\/no-raw-role-check\.js$/,
            tests: /^apps\/web\/src\/view\/lib\/no-raw-role-check\.test\.ts$/,
        },
        // gen-additive-risk.test.ts reads the generator's OUT path, the table
        // the app imports, and the api's hand copy in foods/service.py.
        {
            when: /^(apps\/web\/scripts\/gen-additive-risk\.ts|apps\/web\/src\/view\/lib\/additive-risk\.ts|apps\/api\/foodable_api\/domains\/foods\/service\.py)$/,
            tests: /^apps\/web\/scripts\/gen-additive-risk\.test\.ts$/,
        },
        // ---- scanners that read every source file
        {
            when: /^(apps\/web\/(src|scripts)|scripts)\/.+\.(ts|js)$/,
            tests: /^apps\/web\/src\/web\/route-map\.test\.ts$/,
            incidental: true,
        },
        {
            when: /^apps\/web\/src\/web\/.+\.ts$/,
            tests: /^apps\/web\/src\/copy\/notices-inline-guard\.test\.ts$/,
            incidental: true,
        },
        // field.test.ts globs src/web/**/*.ts for hand-written labels;
        // turbo-forms.test.ts reads pages/v2/settings-household-token.ts
        // and shell.ts.
        {
            when: /^apps\/web\/src\/web\/.+\.ts$/,
            tests: /^apps\/web\/src\/web\/(components\/field|turbo-forms)\.test\.ts$/,
            incidental: true,
        },
        // no-raw-role-check.test.ts scans src/**/*.ts from disk for raw role comparisons.
        {
            when: /^apps\/web\/src\/.+\.ts$/,
            tests: /^apps\/web\/src\/view\/lib\/no-raw-role-check\.test\.ts$/,
            incidental: true,
        },
        // web-drain.test.ts scans src/**/*.{ts,js} for backend imports and
        // DATABASE_URL.
        {
            when: /^apps\/web\/src\/.+\.(ts|js)$/,
            tests: /^scripts\/conventions\/web-drain\.test\.ts$/,
            incidental: true,
        },
        // notices.test.ts globs src/**/*.ts for hand-built allergen and expiry markup.
        {
            when: /^apps\/web\/src\/.+\.ts$/,
            tests: /^apps\/web\/src\/web\/components\/notices\.test\.ts$/,
            incidental: true,
        },
        // toast.test.ts reads every route module, toast-flash.ts and client/toast.js.
        {
            when: /^apps\/web\/src\/web\/(routes\/.+\.ts|components\/toast-flash\.ts|client\/toast\.js)$/,
            tests: /^apps\/web\/src\/web\/components\/toast\.test\.ts$/,
            incidental: true,
        },
        // ui.test.ts asserts no page module imports the retired ui.ts or the old icon functions.
        {
            when: /^apps\/web\/src\/web\/(pages\/.+|loaders)\.ts$/,
            tests: /^apps\/web\/src\/web\/components\/ui\.test\.ts$/,
            incidental: true,
        },
        // shell.test.ts evaluates client/shell.js, which sits outside its import graph.
        {
            when: /^apps\/web\/src\/web\/client\/shell\.js$/,
            tests: /^apps\/web\/src\/web\/shell\.test\.ts$/,
        },
        // geometry.test.ts reads csv.ts for the names the widgets inline beside it.
        {
            when: /^apps\/web\/src\/view\/lib\/csv\.ts$/,
            tests: /^apps\/web\/src\/view\/lib\/geometry\.test\.ts$/,
        },
        // ---- fixtures read from disk
        {
            when: /^apps\/web\/src\/view\/lib\/fixtures\//,
            tests: /^apps\/web\/src\/view\/lib\/(recipe-text|recipe-import|recipe-jsonld|recipe-mentions|social-readers)\.test\.ts$/,
        },
        {
            when: /^apps\/web\/src\/view\/lib\/__fixtures__\/off\//,
            tests: /^apps\/web\/src\/view\/lib\/product-score\.test\.ts$/,
        },
        {
            when: /^apps\/web\/src\/web\/fixtures\//,
            tests: /^apps\/web\/src\/web\/shell(-v2)?\.test\.ts$/,
        },
        // ---- assets
        // Widget templates are assembled by packages/widgets/build.ts and driven by the
        // browser-side tests next to them.
        {
            when: /^packages\/widgets\/src\/templates\//,
            tests: /^(apps\/web\/src\/(widgets|widget-frames)|packages\/widgets\/[^/]+)\.test\.ts$/,
        },
        // The widget harness is started by the tests that check it serves every
        // widget and that its import and Reset reach the real api; nothing
        // imports it.
        {
            when: /^apps\/web\/scripts\/widget-harness\.ts$/,
            tests: /^(apps\/web\/src\/widgets|packages\/widgets\/harness|apps\/web\/tests\/db\/widget-harness\.db)\.test\.ts$/,
        },
        // The app stylesheet layer is asserted by the app-* tests and framed by the
        // widget tests; the token tests read its generated sheets.
        {
            when: /^apps\/web\/public\/app\//,
            tests: /^(apps\/web\/src\/(app-[^/]+|widgets|widget-frames)|packages\/tokens\/src\/(tokens|tokens-v2))\.test\.ts$/,
        },
        // web/assets.test.ts reads every source /app.css and /app.js are
        // assembled from (the stylesheets, the browser scripts and the token
        // sheets the generator writes), none through an import.
        {
            when: /^(apps\/web\/public\/app\/|apps\/web\/src\/web\/client\/|packages\/tokens\/src\/)/,
            tests: /^apps\/web\/src\/web\/assets\.test\.ts$/,
        },
        // Tests that read the app stylesheets from disk: field.test.ts reads
        // legacy.css, the v2 tests read public/app/v2/*.css, recipes.test.ts reads
        // legacy.css for one rule, select-mode.test.ts reads select.css and the v2 token sheets,
        // avatar-sites.test.ts reads settings.css for the Photo card,
        // notifications.test.ts reads layout.css for the inbox gaps and
        // settings-notifications.test.ts reads settings.css for the sections,
        // kitchen-usuals.test.ts reads kitchen.css for the Add a usual grids,
        // recipes-list.test.ts reads recipes.css for the one-line Missing line,
        // recipes-page-ingredients.test.ts reads recipes.css for the warning icon
        // and trends.test.ts reads trends.css for the Calories by day bars.
        {
            when: /^apps\/web\/public\/app\//,
            tests: /^apps\/web\/src\/web\/(avatar-sites|components\/field|components\/v2\/[^/]+|pages\/recipes|pages\/v2\/(select-mode|notifications|settings-notifications|kitchen-usuals|recipes-list|recipes-page-ingredients|trends))\.test\.ts$/,
        },
        // turbo-forms.test.ts reads the generated login page.
        {
            when: /^apps\/web\/public\/login\.html$/,
            tests: /^apps\/web\/src\/web\/turbo-forms\.test\.ts$/,
            incidental: true,
        },
        {
            when: /^apps\/web\/src\/web\/client\//,
            tests: /^apps\/web\/src\/app-(js|assets)\.test\.ts$|^apps\/web\/src\/web\/client\/.+\.test\.ts$/,
        },
        // Tokens generate the CSS the app and widgets ship.
        {
            when: /^packages\/tokens\/(src\/tokens\.ts|gen-tokens\.ts)$/,
            tests: /^(packages\/tokens\/src\/(tokens|tokens-v2)|apps\/web\/src\/(app-brand|app-css|widgets|public-site))\.test\.ts$/,
        },
        // Brand geometry and the generated icons / static assets.
        {
            when: /^(packages\/tokens\/(src\/brand\.ts|gen-icons\.ts)|apps\/web\/public\/(brand\/|fonts\/|favicon|apple-touch-icon|icon-))/,
            tests: /^(packages\/tokens\/src\/brand|apps\/web\/src\/(app-assets|web\/manifest))\.test\.ts$/,
        },
        // The generated login page and its inputs.
        {
            when: /^apps\/web\/(public\/login\.html|public\/robots\.txt|scripts\/gen-login\.ts|scripts\/site-partials\.ts)$/,
            tests: /^apps\/web\/src\/(public-site|oauth)\.test\.ts$/,
        },
        // The copy is pinned by its own tests.
        {
            when: /^apps\/web\/src\/copy\//,
            tests: /^apps\/web\/src\/copy\/[^/]+\.test\.ts$/,
        },
        // The rule test runs oxlint over the fixtures (nothing imports them) and
        // must also run when a rule file is deleted; check-suppressions.test.ts
        // reads its own fixtures the same way.
        {
            when: /^(scripts\/lint-rules\/|\.oxlintrc\.json$)/,
            tests: /^scripts\/lint-rules\/[^/]+\.test\.ts$/,
        },
        {
            when: /^scripts\/migration-safety(\/|\.ts$)/,
            tests: /^scripts\/migration-safety\/[^/]+\.test\.ts$/,
        },
    ];

const CONVENTIONS_TEST = "scripts/conventions/conventions.test.ts";
// Fails when a path a skill watches disappears; deleted paths reach no other
// test, and it is as cheap as the conventions test.
const SKILLS_TEST = "scripts/conventions/skills.test.ts";

const isDoc = (p: string) => /\.md$/.test(p) || p.startsWith("docs/");
const isTest = (p: string) => /\.test\.ts$/.test(p);
const isMigration = (p: string) => /^db\/migrations\//.test(p);
/** The api's Python and the files its tools read (a lint or type error in any). */
const affectsApiLint = (p: string) =>
    /^apps\/api\/.+\.py$/.test(p) ||
    /^apps\/api\/(pyproject\.toml|uv\.lock)$/.test(p);
/**
 * Everything in the api but its docs (the tests read the goldens and fixtures too,
 * the recorded TypeScript answers among them), the database folder its runner and
 * row level security tests read, the root package.json whose scripts (`api:test`)
 * run them, the two deploy files the Caddy guard in apps/api/tests/test_main.py
 * reads (the rest of deploy/ is built by the docker job), the widget build's inputs,
 * and the recipe fixtures the recipes tests parse (apps/web/src/view/lib/fixtures/:
 * each one's text is part of the key its recorded TypeScript answer is filed under).
 */
const affectsApiTests = (p: string) =>
    (/^(apps\/api|db)\//.test(p) ||
        p === "package.json" ||
        p === "deploy/Caddyfile" ||
        p === "deploy/compose.yml" ||
        p.startsWith("apps/web/src/view/lib/fixtures/") ||
        affectsBuiltWidgets(p)) &&
    !isDoc(p);
/**
 * What the widget build reads: its sources, the build itself and the modules it
 * inlines. The api's tests read the built widgets (parity's ui:// hashes against
 * the recordings, tests/mcp/test_resources.py).
 */
const affectsBuiltWidgets = (p: string) =>
    p.startsWith("packages/widgets/src/") ||
    p === "packages/widgets/build.ts" ||
    WIDGET_INLINE_TS.includes(p);
/**
 * The modules the widget sources inline with `@inlinets` (packages/widgets/build.ts):
 * the built widgets carry their code, outside the import graph.
 * check-changed.test.ts keeps this list equal to the markers.
 */
export const WIDGET_INLINE_TS: readonly string[] = [
    "apps/web/src/view/lib/chunk.ts",
    "apps/web/src/view/lib/csv.ts",
    "apps/web/src/view/lib/geometry.ts",
];

/**
 * What openapi.json is generated from, the generated files themselves, and the root
 * package.json whose `contract:gen` script generates them.
 */
const affectsContract = (p: string) =>
    /^apps\/api\/foodable_api\/.+\.py$/.test(p) ||
    /^apps\/api\/(pyproject\.toml|uv\.lock)$/.test(p) ||
    p === "package.json" ||
    /^packages\/contract\/(openapi\.json|package\.json|src\/schema\.d\.ts)$/.test(
        p,
    );
const affectsTypecheck = (p: string) =>
    /\.(ts|tsx|js|mjs|cjs)$/.test(p) ||
    (/\.json$/.test(p) && !p.startsWith(".")) ||
    /^bun\.lock$/.test(p);
/**
 * Code and assets whose behaviour tests pin: any non-test file under src/ or
 * public/. If no test maps to one, run them all.
 */
const isAppSource = (p: string) =>
    /^(apps\/web\/(src|public)|packages\/tokens\/src)\//.test(p) && !isTest(p);

/**
 * The single place the linter (oxlint, `bun run lint`) joins the checks. Runs
 * on `files` (the changed files that still exist), or on the whole tree when
 * `all` is set or the linter's own inputs changed (.oxlintrc.json, the rules
 * in scripts/lint-rules/): a new rule can fail files nobody touched. Null when
 * no lintable file changed. `--no-error-on-unmatched-pattern` keeps a change
 * to nothing but ignored files (the rule fixtures, generated code) from
 * failing with "No files found to lint".
 */
function lintCheck(
    files: readonly string[],
    all: boolean,
    changed: readonly string[] = files,
): Check | null {
    const wholeTree: Check = {
        id: "lint",
        label: "lint: whole tree",
        cmd: ["bun", "run", "lint"],
    };
    if (all) return wholeTree;
    if (
        // `changed`, not `files`: deleting a rule or the config re-judges the
        // whole tree too, and so does a bump of the pinned oxlint (package.json
        // and bun.lock hold the version).
        changed.some((p) =>
            /^(\.oxlintrc\.json|package\.json|bun\.lock|scripts\/lint-rules\/)/.test(
                p,
            ),
        )
    ) {
        return wholeTree;
    }
    const lintable = files.filter((p) => /\.(ts|tsx|js|mjs)$/.test(p));
    if (lintable.length === 0) return null;
    return {
        id: "lint",
        label: `lint: ${lintable.length} file${lintable.length === 1 ? "" : "s"}`,
        cmd: [
            "bun",
            "run",
            "lint",
            "--no-error-on-unmatched-pattern",
            ...lintable,
        ],
    };
}

const FORMAT_ALL: Check = {
    id: "format",
    label: "format: whole tree",
    cmd: ["bun", "run", "format:check"],
};
const TYPECHECK: Check = {
    id: "typecheck",
    label: "typecheck: src, scripts, tests",
    cmd: ["bun", "run", "typecheck"],
};
const API_LINT: Check = {
    id: "api-lint",
    label: "api: ruff, ruff format and pyright (strict)",
    cmd: ["bun", "run", "api:lint"],
};
const API_TEST: Check = {
    id: "api-test",
    label: "api: pytest",
    cmd: ["bun", "run", "api:test"],
};
const CONTRACT: Check = {
    id: "contract",
    label: "contract: regenerate openapi.json and the types, no diff",
    cmd: ["bun", "run", "contract:check"],
};
const TEST_ALL: Check = {
    id: "test",
    label: "test: full suite",
    cmd: ["bun", "run", "test"],
};

export function changedChecks(
    paths: readonly string[],
    opts: ChangedChecksOptions = {},
): Check[] {
    const base = opts.base ?? DEFAULT_BASE;
    const changed = [...new Set(paths)].sort();
    const exists = new Set(opts.files ?? changed);
    const live = changed.filter((p) => exists.has(p));
    const checks: Check[] = [];

    if (opts.all) {
        checks.push(FORMAT_ALL);
        const lint = lintCheck([], true);
        if (lint) checks.push(lint);
        checks.push(
            TYPECHECK,
            TEST_ALL,
            API_LINT,
            API_TEST,
            CONTRACT,
            ...migrationChecks(base),
        );
        return checks;
    }
    if (changed.length === 0) return checks;

    // format
    if (changed.some((p) => FORMAT_ALL_TRIGGERS.some((re) => re.test(p)))) {
        checks.push(FORMAT_ALL);
    } else if (live.length > 0) {
        checks.push({
            id: "format",
            label: `format: ${live.length} file${live.length === 1 ? "" : "s"}`,
            cmd: ["bun", "fmt", "--check", "--ignore-unknown", ...live],
        });
    }

    // lint
    const lint = lintCheck(live, false, changed);
    if (lint) checks.push(lint);

    // the api's lint and types
    if (changed.some(affectsApiLint)) checks.push(API_LINT);

    // typecheck
    if (changed.some(affectsTypecheck)) checks.push(TYPECHECK);

    // tests
    const test = testCheck(changed, exists, opts.imports ?? {});
    if (test) checks.push(test);

    // the api's tests, and the contract they generate
    if (changed.some(affectsApiTests)) checks.push(API_TEST);
    if (changed.some(affectsContract)) checks.push(CONTRACT);

    // migrations
    if (changed.some(isMigration)) {
        checks.push(...migrationChecks(base));
    } else if (
        changed.some(
            (p) =>
                /^db\//.test(p) ||
                /^scripts\/migration-dryrun/.test(p) ||
                /^apps\/api\/foodable_api\/migrate\//.test(p) ||
                p === "scripts/lib/pg/python-migrate.ts",
        )
    ) {
        checks.push(DB_DRYRUN);
    }

    return checks;
}

const DB_DRYRUN: Check = {
    id: "db-dryrun",
    label: "migrations: dry run on a throwaway Postgres",
    cmd: ["bun", "run", "db:dryrun"],
};

function migrationChecks(base: string): Check[] {
    return [
        {
            id: "migration-safety",
            label: `migrations: safety rules vs ${base}`,
            cmd: ["bun", "run", "scripts/migration-safety.ts", "--base", base],
        },
        DB_DRYRUN,
    ];
}

/** file → the files that import it (the inverse of `imports`). */
function invert(
    imports: Readonly<Record<string, readonly string[]>>,
): Map<string, string[]> {
    const importers = new Map<string, string[]>();
    for (const [file, deps] of Object.entries(imports)) {
        for (const dep of deps) {
            const list = importers.get(dep);
            if (list) list.push(file);
            else importers.set(dep, [file]);
        }
    }
    return importers;
}

/** Every file that reaches `start` through imports, `start` excluded. */
function reverseClosure(
    start: string,
    importers: ReadonlyMap<string, readonly string[]>,
): Set<string> {
    const seen = new Set<string>();
    const queue = [start];
    for (let next = queue.pop(); next !== undefined; next = queue.pop()) {
        for (const from of importers.get(next) ?? []) {
            if (from === start || seen.has(from)) continue;
            seen.add(from);
            queue.push(from);
        }
    }
    return seen;
}

function testCheck(
    changed: string[],
    exists: ReadonlySet<string>,
    imports: Readonly<Record<string, readonly string[]>>,
): Check | null {
    if (changed.some((p) => FULL_SUITE.some((re) => re.test(p)))) {
        return TEST_ALL;
    }

    const existingTests = [...exists].filter(isTest);
    const importers = invert(imports);
    const tests = new Set<string>();
    let unmapped = false;

    for (const p of changed) {
        const mapped = new Set<string>();
        const incidental = new Set<string>();
        // A deleted file maps to nothing and needs nothing.
        if (exists.has(p)) {
            if (isTest(p)) {
                mapped.add(p);
            } else {
                const sibling = p.replace(/\.[^./]+$/, ".test.ts");
                if (sibling !== p && exists.has(sibling)) mapped.add(sibling);
            }
            for (const from of reverseClosure(p, importers)) {
                if (isTest(from) && exists.has(from)) mapped.add(from);
            }
        }
        for (const rule of TEST_RULES) {
            if (!rule.when.test(p)) continue;
            const into = rule.incidental ? incidental : mapped;
            for (const t of existingTests) if (rule.tests.test(t)) into.add(t);
        }
        for (const t of mapped) tests.add(t);
        for (const t of incidental) tests.add(t);
        if (mapped.size === 0 && isAppSource(p) && exists.has(p)) {
            unmapped = true;
        }
    }

    if (unmapped) return TEST_ALL;
    if (
        existingTests.length >= FULL_SUITE_RATIO_MIN_TESTS &&
        tests.size > FULL_SUITE_RATIO * existingTests.length
    ) {
        return TEST_ALL;
    }
    if (!changed.every(isDoc)) {
        for (const t of [CONVENTIONS_TEST, SKILLS_TEST]) {
            if (exists.has(t)) tests.add(t);
        }
    }
    if (tests.size === 0) return null;

    const list = [...tests].sort();
    return {
        id: "test",
        label: `test: ${list.length} file${list.length === 1 ? "" : "s"}`,
        // `bun run test` (scripts/test.ts) runs each file with its own
        // workspace's working directory and bunfig; a bare `bun test` at the
        // root would not.
        cmd: ["bun", "run", "test", ...list],
    };
}

// ---------------------------------------------------------------------------
// CLI
// ---------------------------------------------------------------------------

type Cli = {
    base: string;
    list: boolean;
    all: boolean;
    json: boolean;
    /** Use exactly these changed paths instead of asking git. */
    paths: string[] | null;
    /** Keep only the selected checks with these ids. */
    only: string[] | null;
    /** Drop the selected checks with these ids. */
    skip: string[];
};

/** Every id a check can have: `--only` and `--skip` refuse any other, so a
 * typo in CI cannot quietly run nothing. */
export const CHECK_IDS = [
    "format",
    "lint",
    "typecheck",
    "test",
    "api-lint",
    "api-test",
    "contract",
    "db-dryrun",
    "migration-safety",
] as const;

/** The selected checks, narrowed by `--only` and `--skip`. */
export function filterChecks(
    checks: readonly Check[],
    cli: Pick<Cli, "only" | "skip">,
): Check[] {
    return checks.filter(
        (c) =>
            (cli.only === null || cli.only.includes(c.id)) &&
            !cli.skip.includes(c.id),
    );
}

function checkIds(flag: string, value: string | undefined): string[] {
    if (!value) throw new Error(`${flag} needs a comma-separated list of ids`);
    const ids = splitPaths(value);
    for (const id of ids) {
        if (!(CHECK_IDS as readonly string[]).includes(id)) {
            throw new Error(
                `${flag}: unknown check ${id} (one of ${CHECK_IDS.join(", ")})`,
            );
        }
    }
    return ids;
}

export function parseArgs(argv: readonly string[]): Cli {
    const cli: Cli = {
        base: DEFAULT_BASE,
        list: false,
        all: false,
        json: false,
        paths: null,
        only: null,
        skip: [],
    };
    for (let i = 0; i < argv.length; i++) {
        const arg = argv[i]!;
        if (arg === "--list") cli.list = true;
        else if (arg === "--all") cli.all = true;
        else if (arg === "--json") cli.json = true;
        else if (arg === "--base") {
            const value = argv[++i];
            if (!value) throw new Error("--base needs a ref");
            cli.base = value;
        } else if (arg.startsWith("--base=")) {
            cli.base = arg.slice("--base=".length);
        } else if (arg === "--paths") {
            const value = argv[++i];
            if (!value) throw new Error("--paths needs a comma-separated list");
            cli.paths = splitPaths(value);
        } else if (arg.startsWith("--paths=")) {
            cli.paths = splitPaths(arg.slice("--paths=".length));
        } else if (arg === "--only" || arg === "--skip") {
            const ids = checkIds(arg, argv[++i]);
            if (arg === "--only") cli.only = ids;
            else cli.skip = ids;
        } else if (arg.startsWith("--only=")) {
            cli.only = checkIds("--only", arg.slice("--only=".length));
        } else if (arg.startsWith("--skip=")) {
            cli.skip = checkIds("--skip", arg.slice("--skip=".length));
        } else {
            throw new Error(
                `unknown argument ${arg}\nusage: bun run check:changed [--base <ref>] [--list] [--all] [--json] [--paths a,b] [--only <ids>] [--skip <ids>]`,
            );
        }
    }
    return cli;
}

function splitPaths(value: string): string[] {
    return value
        .split(",")
        .map((p) => p.trim())
        .filter((p) => p !== "");
}

function git(args: string[]): string[] {
    const proc = Bun.spawnSync(["git", ...args], {
        stdout: "pipe",
        stderr: "pipe",
    });
    if (proc.exitCode !== 0) {
        throw new Error(
            `git ${args.join(" ")} failed: ${proc.stderr.toString().trim()}`,
        );
    }
    return proc.stdout
        .toString()
        .split("\n")
        .filter((line) => line !== "");
}

/** Committed on this branch ∪ uncommitted ∪ untracked, renames as delete + add. */
function gatherChangedPaths(base: string): string[] {
    return [
        ...new Set([
            ...git(["diff", "--name-only", "--no-renames", `${base}...HEAD`]),
            ...git(["diff", "--name-only", "--no-renames", "HEAD"]),
            ...git(["ls-files", "--others", "--exclude-standard"]),
        ]),
    ];
}

async function existingFiles(): Promise<string[]> {
    const listed = git([
        "ls-files",
        "--cached",
        "--others",
        "--exclude-standard",
    ]);
    const present = await Promise.all(
        listed.map(async (p) => ((await Bun.file(p).exists()) ? p : null)),
    );
    return present.filter((p): p is string => p !== null);
}

// ---------------------------------------------------------------------------
// Import graph
// ---------------------------------------------------------------------------

const CODE_FILE = /\.(ts|tsx|js|mjs)$/;

/**
 * Resolve a relative import specifier from `from` to a file in `fileSet`, or
 * null. The repo writes `./x.js` for `x.ts`, so a `.js` specifier also tries
 * the TypeScript sources; extensionless ones try the usual suffixes and an
 * index file. A bare specifier is in the graph only when it is a workspace
 * package named in `aliases` (see `workspaceAliases`); any other package is not.
 */
export function resolveImport(
    from: string,
    specifier: string,
    fileSet: ReadonlySet<string>,
    aliases: Readonly<Record<string, string>> = {},
): string | null {
    if (!specifier.startsWith(".")) {
        const hit = aliases[specifier];
        return hit !== undefined && fileSet.has(hit) ? hit : null;
    }
    const dir = from.includes("/") ? from.slice(0, from.lastIndexOf("/")) : "";
    const parts: string[] = dir === "" ? [] : dir.split("/");
    for (const seg of specifier.split("/")) {
        if (seg === "." || seg === "") continue;
        if (seg === "..") {
            if (parts.length === 0) return null;
            parts.pop();
        } else {
            parts.push(seg);
        }
    }
    const target = parts.join("/");
    const stem = target.replace(/\.(js|mjs)$/, "");
    const candidates = [
        target,
        `${stem}.ts`,
        `${stem}.tsx`,
        `${target}.ts`,
        `${target}.tsx`,
        `${target}.js`,
        `${target}/index.ts`,
        `${target}/index.js`,
    ];
    return candidates.find((c) => fileSet.has(c)) ?? null;
}

/**
 * Bare import specifier → repo file, for the workspace packages under
 * `packages/` (`@foodable/tokens` → `packages/tokens/src/tokens.ts`), read from
 * their package.json `exports`. Without it a change to a package would select
 * none of the tests of the apps that import it.
 */
export async function workspaceAliases(
    files: readonly string[],
): Promise<Record<string, string>> {
    const aliases: Record<string, string> = {};
    for (const file of files) {
        const dir = /^(packages\/[^/]+)\/package\.json$/.exec(file)?.[1];
        if (!dir) continue;
        let pkg: { name?: string; exports?: unknown };
        try {
            pkg = JSON.parse(await Bun.file(file).text());
        } catch {
            continue;
        }
        if (typeof pkg.name !== "string") continue;
        const exp = pkg.exports;
        const entries: [string, unknown][] =
            typeof exp === "string"
                ? [[".", exp]]
                : exp && typeof exp === "object"
                  ? Object.entries(exp)
                  : [];
        for (const [key, target] of entries) {
            if (typeof target !== "string") continue;
            const name = key === "." ? pkg.name : `${pkg.name}/${key.slice(2)}`;
            aliases[name] = `${dir}/${target.replace(/^\.\//, "")}`;
        }
    }
    return aliases;
}

/**
 * file → repo files it imports, for every code file in `files`. Uses Bun's
 * transpiler to list the specifiers (static, dynamic and re-exports; type-only
 * imports are erased, which is right: they are not a runtime dependency).
 * Unreadable or unparsable files get no edges rather than failing the run.
 */
export async function buildImportGraph(
    files: readonly string[],
    aliases: Readonly<Record<string, string>> = {},
): Promise<Record<string, string[]>> {
    const fileSet = new Set(files);
    const transpilers = {
        ts: new Bun.Transpiler({ loader: "ts" }),
        tsx: new Bun.Transpiler({ loader: "tsx" }),
        js: new Bun.Transpiler({ loader: "js" }),
    };
    const graph: Record<string, string[]> = {};
    await Promise.all(
        files
            .filter((p) => CODE_FILE.test(p) && !p.startsWith("node_modules/"))
            .map(async (file) => {
                const loader = file.endsWith(".tsx")
                    ? "tsx"
                    : file.endsWith(".ts")
                      ? "ts"
                      : "js";
                let found: { path: string }[];
                try {
                    found = transpilers[loader].scanImports(
                        await Bun.file(file).text(),
                    );
                } catch {
                    return;
                }
                const deps = new Set<string>();
                for (const { path } of found) {
                    const hit = resolveImport(file, path, fileSet, aliases);
                    if (hit && hit !== file) deps.add(hit);
                }
                graph[file] = [...deps].sort();
            }),
    );
    return graph;
}

async function runChecks(checks: Check[]): Promise<boolean> {
    const results: { check: Check; ok: boolean; seconds: number }[] = [];
    for (const check of checks) {
        console.log(`\n▶ ${check.label}\n  $ ${shortCmd(check.cmd)}`);
        const started = performance.now();
        let code: number;
        try {
            const proc = Bun.spawn(check.cmd, {
                stdout: "inherit",
                stderr: "inherit",
                stdin: "inherit",
            });
            code = await proc.exited;
        } catch (err) {
            // A missing binary must not skip the summary of the other checks.
            console.error(
                `could not run ${check.cmd[0]}: ${err instanceof Error ? err.message : String(err)}`,
            );
            code = 127;
        }
        results.push({
            check,
            ok: code === 0,
            seconds: (performance.now() - started) / 1000,
        });
    }
    console.log("\nSummary");
    for (const { check, ok, seconds } of results) {
        console.log(
            `  ${ok ? "PASS" : "FAIL"}  ${check.label}  (${seconds.toFixed(1)}s)`,
        );
    }
    return results.every((r) => r.ok);
}

/** argv for display; long file lists are elided. */
function shortCmd(cmd: string[]): string {
    return cmd.length > 12
        ? `${cmd.slice(0, 8).join(" ")} … (+${cmd.length - 8} more)`
        : cmd.join(" ");
}

async function main() {
    const cli = parseArgs(process.argv.slice(2));
    const paths = cli.all ? [] : (cli.paths ?? gatherChangedPaths(cli.base));
    const files = cli.all ? [] : await existingFiles();
    const checks = filterChecks(
        changedChecks(paths, {
            base: cli.base,
            all: cli.all,
            files,
            imports:
                cli.all || paths.length === 0
                    ? {}
                    : await buildImportGraph(
                          files,
                          await workspaceAliases(files),
                      ),
        }),
        cli,
    );

    if (cli.json) {
        console.log(JSON.stringify(checks, null, 2));
        return;
    }

    if (!cli.all) {
        console.log(
            `${paths.length} changed path${paths.length === 1 ? "" : "s"} vs ${cli.base} (committed, uncommitted, untracked)`,
        );
    }
    if (checks.length === 0) {
        console.log("No checks needed.");
        return;
    }
    console.log("Checks:");
    for (const check of checks) console.log(`  - ${check.label}`);
    if (cli.list) return;

    const ok = await runChecks(checks);
    process.exit(ok ? 0 : 1);
}

if (import.meta.main) {
    try {
        await main();
    } catch (err) {
        console.error(err instanceof Error ? err.message : String(err));
        process.exit(1);
    }
}
