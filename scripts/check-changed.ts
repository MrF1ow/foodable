// Run the checks CI would run for the files you changed.
//
//   bun run check:changed [--base <ref>] [--list] [--all] [--json] [--paths a,b]
//
//   --base <ref>  compare against <ref> (default origin/main)
//   --list        print the checks and exit without running them
//   --all         every check, ignoring what changed (CI's push to main lists
//                 the same commands in ci.yml instead of running this script)
//   --json        print the checks as a JSON array and exit (implies --list);
//                 for CI, which feeds each `cmd` to a step
//   --paths a,b   pretend exactly these paths changed (debugging the mapping)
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
//               a path; when a changed non-test file under apps/server/src,
//               apps/server/public or packages/tokens/src has no test mapped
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
    /^apps\/server\/src\/db\//,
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
    /^apps\/server\/src\/mcp\/tools-list\.snapshot\.json$/,
    // Every describeDb test migrates its temp database from db/ (through
    // src/db/testing/pg.ts), and nothing imports a .sql file, so the import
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
        // monorepo.test.ts reads the configs a move of the app can leave
        // pointing at nothing: the linter's overrides, .gitignore, the flags
        // workflow, the testing skill's watches, each workspace's manifest,
        // tsconfig and bunfig, and the app's version and tool-list snapshot. It
        // also compares the uv version in ci.yml with the one in
        // deploy/Dockerfile.api (a Dependabot bump touches only one of them) and
        // scans every deploy/ file for wording.
        {
            when: /^(\.oxlintrc\.json|\.gitignore|\.github\/workflows\/(flags|ci)\.yml|deploy\/.+|\.claude\/skills\/foodable-test\/SKILL\.md|(apps|packages)\/[^/]+\/(package\.json|tsconfig\.json|bunfig\.toml)|apps\/server\/src\/(version\.ts|mcp\/tools-list\.snapshot\.json))$/,
            tests: /^scripts\/conventions\/monorepo\.test\.ts$/,
        },
        // docs-drift.test.ts reads docs/agents/app-styling.md, the shipped app CSS, .env.example
        // and the flag table.
        {
            when: /^(docs\/agents\/app-styling\.md|\.env\.example|apps\/server\/public\/app\/.+\.css|apps\/server\/src\/flags\.ts)$/,
            tests: /^apps\/server\/src\/docs-drift\.test\.ts$/,
        },
        {
            when: /^flags\/rollout\.yml$/,
            tests: /^apps\/server\/src\/flags-rollout\.test\.ts$/,
        },
        {
            when: /^docs\/fetcher\.md$/,
            tests: /^apps\/server\/src\/fetch-safe\.test\.ts$/,
        },
        // restock-runner.test.ts reads the web's boot (index.ts): the web
        // starts no restock runner of its own (Q15, the api's job does).
        {
            when: /^apps\/server\/src\/index\.ts$/,
            tests: /^apps\/server\/src\/restock-runner\.test\.ts$/,
        },
        // preview-diff.test.ts runs real git in a temporary repository and
        // builds shot folders in temporary directories.
        {
            when: /^apps\/server\/scripts\/preview-diff\.ts$/,
            tests: /^apps\/server\/scripts\/preview-diff\.test\.ts$/,
        },
        // The parity recordings and what they are made from. The tests read
        // the goldens, fixtures and call list from disk, and re-record from
        // seed.sql, which no import reaches.
        {
            when: /^(scripts\/parity\/|apps\/api\/tests\/(parity|fixtures)\/|apps\/server\/tests\/parity\/(pages\/|assets\.json))/,
            tests: /^apps\/server\/tests\/parity\/.+\.test\.ts$/,
        },
        // api-failure-log.test.ts reads the api's secret path prefixes
        // (core/log_paths.py) to hold the web's list (net.ts) in step.
        {
            when: /^apps\/api\/foodable_api\/core\/log_paths\.py$/,
            tests: /^apps\/server\/src\/web\/api-failure-log\.test\.ts$/,
        },
        // migrate-python.test.ts runs the Python runner against the Bun one and
        // compares their ledgers and schemas; nothing imports the Python.
        {
            when: /^apps\/api\/foodable_api\/migrate\//,
            tests: /^apps\/server\/src\/db\/migrate-python\.test\.ts$/,
        },
        // ---- scanners that read every source file
        {
            when: /^(apps\/server\/(src|scripts)|scripts)\/.+\.(ts|js)$/,
            tests: /^apps\/server\/src\/(flags|web\/route-map)\.test\.ts$/,
            incidental: true,
        },
        {
            when: /^apps\/server\/src\/web\/.+\.ts$/,
            tests: /^apps\/server\/src\/copy\/notices-inline-guard\.test\.ts$/,
            incidental: true,
        },
        // permissions.test.ts scans src/mcp/tools for every runDestructive
        // call, so TOOL_ACTIONS stays in step with the guarded tools.
        {
            when: /^apps\/server\/src\/mcp\/tools\/.+\.ts$/,
            tests: /^apps\/server\/src\/domain\/permissions\.test\.ts$/,
            incidental: true,
        },
        // field.test.ts globs src/web/**/*.ts for hand-written labels;
        // turbo-forms.test.ts reads pages/v2/settings-household-token.ts
        // and shell.ts.
        {
            when: /^apps\/server\/src\/web\/.+\.ts$/,
            tests: /^apps\/server\/src\/web\/(components\/field|turbo-forms)\.test\.ts$/,
            incidental: true,
        },
        // actor-allowlist.test.ts scans src/**/*.ts for runAsSystem callers.
        {
            when: /^apps\/server\/src\/.+\.ts$/,
            tests: /^apps\/server\/src\/db\/actor-allowlist\.test\.ts$/,
            incidental: true,
        },
        // no-raw-role-check.test.ts scans src/**/*.ts from disk for raw role comparisons.
        {
            when: /^apps\/server\/src\/.+\.ts$/,
            tests: /^apps\/server\/src\/domain\/no-raw-role-check\.test\.ts$/,
            incidental: true,
        },
        // notices.test.ts globs src/**/*.ts for hand-built allergen and expiry markup.
        {
            when: /^apps\/server\/src\/.+\.ts$/,
            tests: /^apps\/server\/src\/web\/components\/notices\.test\.ts$/,
            incidental: true,
        },
        // toast.test.ts reads every route module, toast-flash.ts and client/toast.js.
        {
            when: /^apps\/server\/src\/web\/(routes\/.+\.ts|components\/toast-flash\.ts|client\/toast\.js)$/,
            tests: /^apps\/server\/src\/web\/components\/toast\.test\.ts$/,
            incidental: true,
        },
        // ui.test.ts asserts no page module imports the retired ui.ts or the old icon functions.
        {
            when: /^apps\/server\/src\/web\/(pages\/.+|loaders)\.ts$/,
            tests: /^apps\/server\/src\/web\/components\/ui\.test\.ts$/,
            incidental: true,
        },
        // shell.test.ts evaluates client/shell.js, which sits outside its import graph.
        {
            when: /^apps\/server\/src\/web\/client\/shell\.js$/,
            tests: /^apps\/server\/src\/web\/shell\.test\.ts$/,
        },
        {
            when: /^apps\/server\/src\/domain\/csv\.ts$/,
            tests: /^apps\/server\/src\/domain\/geometry\.test\.ts$/,
        },
        // ---- fixtures read from disk
        // household.test.ts runs the backfill statement of this migration from the file.
        {
            when: /^db\/migrations\/20261121230000_member_agent_delete\.sql$/,
            tests: /^apps\/server\/src\/db\/household\.test\.ts$/,
        },
        {
            when: /^apps\/server\/src\/domain\/fixtures\//,
            tests: /^apps\/server\/src\/(domain\/(recipe-text|recipe-import|recipe-jsonld|recipe-mentions|social-readers)|db\/recipes|mcp)\.test\.ts$/,
        },
        {
            when: /^apps\/server\/src\/domain\/__fixtures__\/off\//,
            tests: /^apps\/server\/src\/domain\/product-score\.test\.ts$/,
        },
        {
            when: /^apps\/server\/src\/web\/fixtures\//,
            tests: /^apps\/server\/src\/web\/shell(-v2)?\.test\.ts$/,
        },
        // ---- assets
        // Widget templates are assembled by packages/widgets/build.ts and driven by the
        // browser-side tests next to them.
        {
            when: /^packages\/widgets\/src\/templates\//,
            tests: /^(apps\/server\/src\/(widgets|widget-frames)|packages\/widgets\/[^/]+)\.test\.ts$/,
        },
        // The widget harness is started by the tests that check it serves every
        // widget; nothing imports it.
        {
            when: /^apps\/server\/scripts\/widget-harness\.ts$/,
            tests: /^(apps\/server\/src\/widgets|packages\/widgets\/harness)\.test\.ts$/,
        },
        // The app stylesheet layer is asserted by the app-* tests and framed by the
        // widget tests; the token tests read its generated sheets.
        {
            when: /^apps\/server\/public\/app\//,
            tests: /^(apps\/server\/src\/(app-[^/]+|widgets|widget-frames)|packages\/tokens\/src\/(tokens|tokens-v2))\.test\.ts$/,
        },
        // web/assets.test.ts reads every source /app.css, /app.js, /app-v2.css
        // and /app-v2.js are assembled from (the stylesheets, the browser
        // scripts and the token sheets the generator writes), none through an
        // import.
        {
            when: /^(apps\/server\/public\/app\/|apps\/server\/src\/web\/client\/|packages\/tokens\/src\/)/,
            tests: /^apps\/server\/src\/web\/assets\.test\.ts$/,
        },
        // Tests that read the app stylesheets from disk: field.test.ts reads
        // app.css, the v2 tests read public/app/v2/*.css, recipes.test.ts reads
        // app.css for one rule, select-mode.test.ts reads select.css and the v2 token sheets,
        // avatar-sites.test.ts reads settings.css for the Photo card,
        // notifications.test.ts reads layout.css for the inbox gaps and
        // settings-notifications.test.ts reads settings.css for the sections,
        // kitchen-usuals.test.ts reads kitchen.css for the Add a usual grids,
        // recipes-list.test.ts reads recipes.css for the one-line Missing line,
        // recipes-page-ingredients.test.ts reads recipes.css for the warning icon
        // and trends.test.ts reads trends.css for the Calories by day bars.
        {
            when: /^apps\/server\/public\/app\//,
            tests: /^apps\/server\/src\/web\/(avatar-sites|components\/field|components\/v2\/[^/]+|pages\/recipes|pages\/v2\/(select-mode|notifications|settings-notifications|kitchen-usuals|recipes-list|recipes-page-ingredients|trends))\.test\.ts$/,
        },
        // turbo-forms.test.ts reads the generated login page.
        {
            when: /^apps\/server\/public\/login\.html$/,
            tests: /^apps\/server\/src\/web\/turbo-forms\.test\.ts$/,
            incidental: true,
        },
        {
            when: /^apps\/server\/src\/web\/client\//,
            tests: /^apps\/server\/src\/app-(js|assets)\.test\.ts$|^apps\/server\/src\/web\/client\/.+\.test\.ts$/,
        },
        // Tokens generate the CSS the app and widgets ship.
        {
            when: /^packages\/tokens\/(src\/tokens\.ts|gen-tokens\.ts)$/,
            tests: /^(packages\/tokens\/src\/(tokens|tokens-v2)|apps\/server\/src\/(app-brand|app-css|widgets|public-site))\.test\.ts$/,
        },
        // Brand geometry and the generated icons / static assets.
        {
            when: /^(packages\/tokens\/(src\/brand\.ts|gen-icons\.ts)|apps\/server\/public\/(brand\/|fonts\/|favicon|apple-touch-icon|icon-))/,
            tests: /^(packages\/tokens\/src\/brand|apps\/server\/src\/(app-assets|web\/manifest))\.test\.ts$/,
        },
        // The generated login page and its inputs.
        {
            when: /^apps\/server\/(public\/login\.html|public\/robots\.txt|scripts\/gen-login\.ts|scripts\/site-partials\.ts)$/,
            tests: /^apps\/server\/src\/(public-site|oauth)\.test\.ts$/,
        },
        // Tool copy and the agent surface are pinned by the MCP tests.
        {
            when: /^apps\/server\/src\/copy\//,
            tests: /^apps\/server\/src\/(mcp|mcp\.format)\.test\.ts$|^apps\/server\/src\/copy\/[^/]+\.test\.ts$/,
        },
        {
            when: /^apps\/server\/src\/mcp(\/|\.ts$)/,
            tests: /^apps\/server\/src\/(mcp|mcp\.format)\.test\.ts$|^apps\/server\/src\/mcp\/[^/]+\.test\.ts$/,
        },
        // The rule test runs oxlint over the fixtures (nothing imports them) and
        // must also run when a rule file is deleted; check-suppressions.test.ts
        // reads its own fixtures the same way.
        {
            when: /^(scripts\/lint-rules\/|\.oxlintrc\.json$)/,
            tests: /^scripts\/lint-rules\/[^/]+\.test\.ts$/,
        },
        // food-merge-job.test.ts spawns the script instead of importing it.
        {
            when: /^apps\/server\/scripts\/merge-duplicate-foods\.ts$/,
            tests: /^apps\/server\/src\/domain\/food-merge-job\.test\.ts$/,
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
 * Everything in the api but its docs (the tests read the goldens and fixtures too),
 * the database folder its runner and row level security tests read, the root
 * package.json whose scripts (`api:test`) run them, the two deploy files the
 * Caddy guard in apps/api/tests/test_main.py reads (the rest of deploy/ is built
 * by the docker job), the widget build's inputs and the TS tools-list snapshot.
 */
const affectsApiTests = (p: string) =>
    (/^(apps\/api|db)\//.test(p) ||
        p === "package.json" ||
        p === "deploy/Caddyfile" ||
        p === "deploy/compose.yml" ||
        affectsBuiltWidgets(p) ||
        p === "apps/server/src/mcp/tools-list.snapshot.json") &&
    !isDoc(p);
/**
 * What the widget build reads: its sources, the build itself and the modules it
 * inlines. The api's tests read the built widgets (parity's ui:// hashes against
 * the recordings, tests/mcp/test_resources.py), as test_snapshot.py reads the TS
 * tools-list snapshot its copy must equal.
 */
const affectsBuiltWidgets = (p: string) =>
    p.startsWith("packages/widgets/src/") ||
    p === "packages/widgets/build.ts" ||
    WIDGET_INLINE_TS.includes(p);
/**
 * The TS modules the api's cross-server tests load from apps/server/src through
 * bun (tests/support/ts_server.py, which opens the TS pool with db/sql.ts and
 * db/actor.ts), so a row one server writes is read back, or an action undone, by
 * the other:
 * - the guard tests (apps/api/tests/core/test_guard.py) record and undo agent
 *   actions with the TS guard (db/agent-actions.ts, domain/agent-actions.ts,
 *   domain/settings.ts for the switches) and compare the api's AGENT_TABLES and
 *   guard texts with mcp/shared.ts;
 * - the domain tests (apps/api/tests/domains/<domain>/test_service.py) read and
 *   write profiles, notification settings, rules, water and weight with the TS
 *   adapters (db/profiles.ts, db/notifications.ts, db/rules.ts, db/nutrition.ts)
 *   and domain modules (domain/notifications.ts, domain/rules.ts), and pin the
 *   calendar against domain/tz.ts and weight units and text against
 *   domain/units.ts, normalize.ts and weight-write.ts;
 * - the household tests (apps/api/tests/domains/household/test_service.py)
 *   read and write the household's config, members, roles and ownership, invites,
 *   bot token, pictures, location and agent switches with the TS adapters
 *   (db/household.ts, db/invites.ts, db/tokens.ts, db/avatars.ts, db/settings.ts)
 *   and parse a config change and a new member with household.ts, minting a token
 *   with household-token.ts;
 * - the removal tests (apps/api/tests/core/test_person_removal.py) remove a person
 *   on a twin of the api's database with TS's own removal, delete_account through
 *   mcp/server.ts's handleMcp among them, and compare every table;
 * - the foods tests (apps/api/tests/domains/foods/) merge foods on a twin with
 *   TS's mergeFoods (domain/foods.ts over db/foods.ts), read and write catalog
 *   rows with db/foods.ts, and check name keys, the word search, unit conversion
 *   (domain/food-quantity.ts, domain/quantity.ts) and the product score
 *   (domain/product-score.ts, domain/product-score-display.ts) against TS over a
 *   generated corpus, and sum a day's meals as db/nutrition.ts and mcp/shared.ts
 *   do, and search as the web's /api/foods/search does (food-search.ts);
 * - the Open Food Facts client tests (apps/api/tests/core/test_food_source.py)
 *   read odd product bodies and bodies that are not JSON with foods.ts's
 *   fetchProductFromOFF and fetchProductsByNameFromOFF and bucket their failures
 *   with analytics.ts's categorizeError;
 * - the nutrition tests (apps/api/tests/domains/nutrition/, tests/core/
 *   test_insights.py) log the same meals through TS's mealWriteFromItems
 *   (meal-write.ts) and insertMeal and read both servers' meals back, resolve
 *   logged_at as domain/tz.ts and domain/import.ts do over a generated corpus,
 *   round-trip meals.csv through domain/export.ts's buildMealsCsv and
 *   domain/csv.ts's parser, and render trends and patterns as domain/insights.ts
 *   does;
 * - the argument kinds test (apps/api/tests/parity/test_argument_kinds.py) reads
 *   every ported tool's zod input schema from mcp/server.ts's registerTools.
 * - the kitchen tests (apps/api/tests/domains/kitchen/) run stock moves, put-away
 *   and tosses on a twin with TS's applyMovement, discardFridgeItem and
 *   putAwayGroceryLines (domain/stock.ts over db/stock.ts, db/fridge.ts,
 *   db/grocery.ts and db/foods.ts, ids from domain/ids.ts), undo the api's guarded
 *   kitchen writes with the TS guard, and run the restock check as
 *   restock-runner.ts does (domain/restock.ts);
 * - the recipes tests (apps/api/tests/domains/recipes/) run recipe, version,
 *   portion, plan and draft writes on a twin with TS's createRecipe,
 *   addRecipeIngredientById, setPersonPortion and importRecipeFromText
 *   (domain/recipes.ts), setRecipeVariant (domain/recipe-variants.ts) and
 *   planRecipe (domain/plan.ts), over db/recipes.ts and db/plans.ts, and import
 *   links and text and align versions with TS's importRecipeFromUrl,
 *   importRecipeFromSharedText (domain/recipe-import.ts, over db/fetch-memory.ts
 *   and db/social-readers.ts), alignChange and resetVariant, and read a share
 *   link and its portable document as web/routes/share-links-load.ts does
 *   (domain/sharing.ts over db/share-links.ts), and cook through TS's web cook
 *   sheet (the app from index.ts, signed in with site-session.ts's
 *   mintSiteSession) to compare the REST cook with it;
 * - the safe fetcher test (apps/api/tests/core/test_safe_fetch.py) decodes pages
 *   through fetch-safe.ts's createSafeFetcher;
 * - the notices, agent and export tests (apps/api/tests/domains/notices/,
 *   tests/domains/agent/, the export half of tests/domains/nutrition/
 *   test_service.py) read and write the inbox with TS's
 *   syncHouseholdNotifications, markRead, snooze, setPref and
 *   dismiss (db/notifications.ts, db/notice-dismissals.ts), list and undo agent
 *   actions both ways (domain/agent-actions.ts over db/agent-actions.ts), and
 *   build and sign exports as domain/export.ts and domain/export-link.ts do;
 * - the export route's twin tests (tests/domains/nutrition/test_routes.py)
 *   download an api-issued link through exports-route.ts and spend the person's
 *   bucket with rate-limit.ts's checkRateLimit;
 * - the one-tap notice tests (tests/domains/notices/test_routes.py) act as
 *   domain/notice-actions.ts's actOnNotice does, with the web's stores and
 *   householdClock (db/restock.ts, db/weigh-ins.ts);
 * A change to one of these, or to anything they import, can break that, and on a
 * PR only check-changed decides whether the api tests run. check-changed.test.ts
 * keeps this list equal to what the Python tests import; a phase that ports a
 * domain adds the modules its tests load.
 */
export const API_TS_ENTRIES: readonly string[] = [
    "apps/server/src/analytics.ts",
    "apps/server/src/db/actor.ts",
    "apps/server/src/db/agent-actions.ts",
    "apps/server/src/db/avatars.ts",
    "apps/server/src/db/fetch-memory.ts",
    "apps/server/src/db/foods.ts",
    "apps/server/src/db/fridge.ts",
    "apps/server/src/db/grocery.ts",
    "apps/server/src/db/household.ts",
    "apps/server/src/db/invites.ts",
    "apps/server/src/db/notice-dismissals.ts",
    "apps/server/src/db/notifications.ts",
    "apps/server/src/db/nutrition.ts",
    "apps/server/src/db/plans.ts",
    "apps/server/src/db/profiles.ts",
    "apps/server/src/db/recipes.ts",
    "apps/server/src/db/restock.ts",
    "apps/server/src/db/rules.ts",
    "apps/server/src/db/settings.ts",
    "apps/server/src/db/share-links.ts",
    "apps/server/src/db/social-readers.ts",
    "apps/server/src/db/sql.ts",
    "apps/server/src/db/stock.ts",
    "apps/server/src/db/tokens.ts",
    "apps/server/src/db/weigh-ins.ts",
    "apps/server/src/domain/agent-actions.ts",
    "apps/server/src/domain/csv.ts",
    "apps/server/src/domain/export-link.ts",
    "apps/server/src/domain/export.ts",
    "apps/server/src/domain/food-quantity.ts",
    "apps/server/src/domain/foods.ts",
    "apps/server/src/domain/ids.ts",
    "apps/server/src/domain/import.ts",
    "apps/server/src/domain/insights.ts",
    "apps/server/src/domain/notice-actions.ts",
    "apps/server/src/domain/notifications.ts",
    "apps/server/src/domain/plan.ts",
    "apps/server/src/domain/product-score-display.ts",
    "apps/server/src/domain/product-score.ts",
    "apps/server/src/domain/quantity.ts",
    "apps/server/src/domain/recipe-import.ts",
    "apps/server/src/domain/recipe-variants.ts",
    "apps/server/src/domain/recipes.ts",
    "apps/server/src/domain/restock.ts",
    "apps/server/src/domain/rules.ts",
    "apps/server/src/domain/settings.ts",
    "apps/server/src/domain/sharing.ts",
    "apps/server/src/domain/stock.ts",
    "apps/server/src/domain/tz.ts",
    "apps/server/src/domain/units.ts",
    "apps/server/src/exports-route.ts",
    "apps/server/src/fetch-safe.ts",
    "apps/server/src/food-search.ts",
    "apps/server/src/foods.ts",
    "apps/server/src/household-token.ts",
    "apps/server/src/household.ts",
    "apps/server/src/index.ts",
    "apps/server/src/mcp/server.ts",
    "apps/server/src/mcp/shared.ts",
    "apps/server/src/meal-write.ts",
    "apps/server/src/normalize.ts",
    "apps/server/src/rate-limit.ts",
    "apps/server/src/restock-runner.ts",
    "apps/server/src/site-session.ts",
    "apps/server/src/web/routes/share-links-load.ts",
    "apps/server/src/weight-write.ts",
];
/**
 * The modules the widget sources inline with `@inlinets` (packages/widgets/build.ts):
 * the built widgets carry their code, outside the import graph.
 * check-changed.test.ts keeps this list equal to the markers.
 */
export const WIDGET_INLINE_TS: readonly string[] = [
    "apps/server/src/chunk.ts",
    "apps/server/src/domain/csv.ts",
    "apps/server/src/domain/geometry.ts",
];
/** What those modules load outside the import graph: their npm packages. */
const API_TS_PACKAGES = ["apps/server/package.json", "bun.lock"];

/** Every file `starts` reach through imports, `starts` included. */
function forwardClosure(
    starts: readonly string[],
    imports: Readonly<Record<string, readonly string[]>>,
): Set<string> {
    const seen = new Set(starts);
    const queue = [...starts];
    for (let next = queue.pop(); next !== undefined; next = queue.pop()) {
        for (const dep of imports[next] ?? []) {
            if (seen.has(dep)) continue;
            seen.add(dep);
            queue.push(dep);
        }
    }
    return seen;
}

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
    /^(apps\/server\/(src|public)|packages\/tokens\/src)\//.test(p) &&
    !isTest(p);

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

    // the api's tests (with the TS the cross-server ones load), and the contract
    // they generate
    const apiTs = forwardClosure(API_TS_ENTRIES, opts.imports ?? {});
    if (
        changed.some(
            (p) =>
                affectsApiTests(p) ||
                apiTs.has(p) ||
                API_TS_PACKAGES.includes(p),
        )
    ) {
        checks.push(API_TEST);
    }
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
                p === "apps/server/src/db/testing/python-migrate.ts",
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
};

export function parseArgs(argv: readonly string[]): Cli {
    const cli: Cli = {
        base: DEFAULT_BASE,
        list: false,
        all: false,
        json: false,
        paths: null,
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
        } else {
            throw new Error(
                `unknown argument ${arg}\nusage: bun run check:changed [--base <ref>] [--list] [--all] [--json] [--paths a,b]`,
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
    const checks = changedChecks(paths, {
        base: cli.base,
        all: cli.all,
        files,
        imports:
            cli.all || paths.length === 0
                ? {}
                : await buildImportGraph(files, await workspaceAliases(files)),
    });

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
