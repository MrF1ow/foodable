# CLAUDE.md

Guidance for Claude Code (claude.ai/code) in this repository: the rules that apply to almost every change. Each app's own `CLAUDE.md` holds the rules near its code; subsystem detail lives in `docs/agents/`, and each section below says when to read which doc.

## Project Overview

Foodable is a self-hosted MCP platform for one household. It is a fork of `akutishevsky/nutrition-mcp`; the GitHub repo remains https://github.com/MrF1ow/foodable. It is not a public hosted service. Two apps share one Postgres:

- **`apps/api/`** (Python 3.14, uv): FastAPI `/api/v1` and FastMCP `/mcp`. It owns the data, sign-in, sessions, OAuth, permissions, the agent guard, feature flags, the background jobs and the migration runner. **Before touching it, read `apps/api/CLAUDE.md`.**
- **`apps/web/`** (Bun, Hono): the household pages. It opens no database and decides no permission: it renders what the api returns, through the typed client in `packages/contract`. **Before touching it, read `apps/web/CLAUDE.md`.**
- `packages/contract` (the api's OpenAPI document and the generated TS client, `bun run contract:gen`), `packages/tokens` (design tokens and brand), `packages/widgets` (the chat widgets), `db/` (migrations and bootstrap), `deploy/` (the three images, the Caddyfile, `compose.yml`, Railway IaC), and the repo tooling in `scripts/`.

One origin: Caddy (`deploy/Caddyfile`) sends `/mcp`, `/api/v1/*`, sign-in, OAuth and `/exports/*` to the api, and every other path to the web. App code and tests run with their app folder as the working directory; root scripts call into the apps with `--cwd` or `--directory`, so run them from the root. The version lives only in the root `package.json` (both apps read it); releases are a version-bump PR opened by `bun run release`, which `.github/workflows/release.yml` tags `v<version>` on main with notes grouped by PR label (`.github/release.yml`); see "Releases" in `CONTRIBUTING.md`.

## Architecture rules

Follow these for every change.

- **Subtract before you add.** Remove what a change makes dead before adding what it needs.
- **Moves before changes.** A file move ships with zero behaviour change. Feature diffs after it stay small and reviewable.
- **Expand, backfill, switch, contract.** Every schema change ships as additive columns or tables, then a backfill, then code reads the new shape, then a later migration drops the old shape. No migration is destructive and backfilling in the same step.
- **Keep the mature nutrition stack untouched.** Meals keep their denormalized totals (`calories`, `protein_g`, and the rest). Insights, widgets, goals, import, and export keep reading those columns.
- **The api decides, the web renders.** Every read and write, and every "may this person do that", is the api's. The web shows what `allowed_actions` and the view payloads say; it never re-implements a rule or reaches Postgres.
- **Pure functions plus thin adapters.** In the api, rules live in a domain's `service.py`, SQL in its `repository.py`, and `routes.py` and `tools.py` only adapt; a domain calls another domain's service, never its repository (a few older reads are grandfathered). Cross-cutting code lives once in `core/`. `apps/api/CLAUDE.md` has the shape.
- **Destructive agent tools go through the guard.** A tool that deletes, clears or overwrites what a person set writes through `run_destructive` (`apps/api/foodable_api/core/guard.py`): it records the rows it will change before writing, is refused when a switch is Off or the role forbids it, and can be undone for 24 h in Settings › AI connections. A new one needs its `TOOL_ACTIONS` entry (`core/permissions.py`) and a scenario in `apps/api/tests/core/test_guard.py`. Notifications are sent only after the commit.
- **One household per deploy stays.** New tables still carry `household_id` and the same RLS shape, for consistency and for a future multi-household option.

Host-agnostic config: optional `PUBLIC_ORIGIN`, explicit `APP_ENV` and `CLIENT_IP_SOURCE` (never inferred from a platform); see `.env.example` and `docs/self-hosting.md`. The web image keeps `--smol`. English only; do not restore locale switchers, `set_language`, or per-locale copy files. There is one accent, the logo green `#28cf8b` (`BRAND_GREEN` in `packages/tokens/src/brand.ts`, `--accent` in `packages/widgets/src/shared/tokens.css`), the same in both themes, on the app, the login page, the widgets and the icons alike. Text on an accent fill uses `--on-accent`, never `--bg` or white. The brand icons are generated from `packages/tokens/src/brand.ts` (`bun run gen:icons`); do not hand-edit them.

## Conventions and skills

PR titles, blast radius, branch naming, file naming and migration lint live in [`scripts/conventions/`](scripts/conventions/) and [`CONTRIBUTING.md`](CONTRIBUTING.md) ("Naming"): kebab-case for TS and docs, snake_case for Python. Repo-specific agent workflows are in [`.claude/skills/`](.claude/skills/).

**Design source of truth.** `~/Projects/designs/Foodable/Foodable Design.figcraft` (fonts in `~/Projects/designs/Foodable/fonts/`), open in the FigCraft app, holds every screen, the chat widgets and the design tokens. It is **read-only**: read it with the FigCraft MCP tools (`inspect_document`, `get_node`, `screenshot`, read-only `run_command`s such as `variable.list`), and never edit or save it. When the code and the design disagree, change the code or ask the design owner.

**Planning.** Plans and planned work are kept outside this repo. PR bodies, commits and code comments do not reference them.

**Testing and verifying.** The `foodable-test` skill is how to run and verify Foodable: an isolated local stack (api, web, or both behind Caddy), which tool fits which change, and what never to touch. Use it before starting either app, the tests, `check:nav`, the previews, the widget harness or e2e. Verify that any dependency version you pin is current and not deprecated.

## Ways to hurt yourself

- **Deploying production.** Merging to main deploys nothing: the owner deploys caddy, api and web by hand with `railway up` from a clean main (`deploy/railway/cutover.md`), with a backup and `bun run db:rehearse` first when it migrates. Never push to `main`; land through a PR, and put new behaviour behind a flag (`FLAGS` in `apps/api/foodable_api/core/flags.py`).
- **Touching production data.** Production Postgres is internal-only. Reach it through `bun run db:rehearse` (it works on a copy), or `railway ssh` when the user asks. A dev server, test or migration pointed at it writes to the household's real data; never do that.
- **Destructive migrations.** The api's pre-deploy runs `python -m foodable_api.migrate` on every production deploy, so a dropped column is gone in production. Expand, backfill, switch, contract: never drop and backfill in the same step. `scripts/migration-safety.ts` (the `migrations` job) lints this (see Migrations); splitting the steps is on you.
- **Changing Railway.** `deploy/railway/railway.ts` changes nothing until someone runs `railway config apply`, and its plan stays a no-op while it matches Railway. Run no `railway` command (`up`, plan or apply included) unless the owner asks for that exact step.
- **Leaking `.env`.** It may hold real secrets. Never print it, copy it into a fixture, or commit it; use the URL from `bun run db:dev url` locally. Bun auto-loads `.env` (and the root scripts pass it to the web), and `bun run db:dev` defaults to the user's own dev database unless `FOODABLE_PG_DIR` and `FOODABLE_PG_PORT` are set: read the `foodable-test` skill first.
- **Editing the design file.** `~/Projects/designs/Foodable/Foodable Design.figcraft` is read-only; a save overwrites the design owner's source of truth (see "Design source of truth").
- **Bypassing protection.** Never use `gh pr merge --admin`, push to `main`, or create, edit or delete rulesets. `.claude/settings.json` denies these for Claude Code only; other tools are bound by this rule alone.

## Hit every surface

A change may need to reach more than the file you edit. `foodable-test` says which tool verifies which surface.

- **MCP tools:** adding, renaming or removing one needs the owner's answer first (the tool list is pinned to the TS recording); the question and every file and test it moves are in `docs/agents/mcp-server.md`, "Adding, renaming or removing a tool".
- **api routes:** `bun run contract:gen` regenerates `packages/contract`; CI fails when it is stale (`contract:check`).
- **Household web app:** the page, its route, `bun run check:nav`, and a look with `bun run preview:app`.
- **Chat widgets:** the widget partials, the `packages/widgets` tests and `apps/web/src/widgets.test.ts`, and `bun run harness`.
- **Flags:** exercise the change with the flag on and off.
- **Both MCP protocol eras:** `2026-07-28` and `2025-11-25`, through `apps/api/tests/mcp/test_http.py`.
- **Migrations:** `bun run db:dryrun`, and the phased workflow in "Migrations".
- **Data export and import:** the CSV shapes stay round-trippable (`meals.csv` re-imports).
- **Docs:** `docs/`, `docs/agents/`, `CONTRIBUTING.md`, this file and the apps' `CLAUDE.md`, when behaviour or a command changes.

## Subsystem reference docs

Read the doc before you change its area. Each one keeps invariants that were real bugs.

- **The MCP server.** FastMCP in both protocol eras, recorded tool schemas, the per-viewer `tools/list`, auth and the snapshot. Before touching `apps/api/foodable_api/core/mcp*.py`, a domain's `tools.py`, `apps/api/tests/mcp/` or the FastMCP pin, read `docs/agents/mcp-server.md`.
- **Chat widgets (MCP Apps).** Cards built from `packages/widgets/src/` partials, served by the api as `ui://widget/v2/<file>`, under a deny-all CSP with an exact host handshake. Before touching `packages/widgets/`, the harness, or a tool's `_meta.ui` / output schema, read `docs/agents/widgets.md` (and `packages/widgets/STYLE_GUIDE.md`).
- **Bulk meal import.** `start_meal_import` (widget, parses in the browser) and `bulk_import_meals` share one write path in the api's nutrition domain, and every meal write resolves `logged_at` through `parse_logged_at`. Before touching either tool, the CSV parser or a write path's timestamp handling, read `docs/agents/meal-import.md`.
- **Data export.** `export_all_data` and Settings › Export make a ZIP of CSVs behind a 60-minute HMAC link. Before touching export, the CSV builders or `/exports/{token}`, read `docs/agents/data-export.md`.
- **Login, routes and Turbo.** Canonical paths are `APP_PATHS` in `apps/web/src/web/route-map.ts`; the login template is the only generated public HTML; Turbo 8 drives navigation (303 on POST success, 4xx in place, 401 for expired-session POSTs). Before touching routes, the login page, static assets, `shell.js` or a `data-turbo` opt-out, read `docs/agents/web-app.md`.
- **Household app styling.** `/app.css` plus `/app-v2.css` (the `fd-` shell); tokens from `packages/tokens/src/tokens.ts` (`bun run gen:tokens`); pages use the `fd-` components, never hand-written markup. Before touching `apps/web/public/app/`, `packages/tokens/`, `apps/web/src/web/components/` or writing page markup, read `docs/agents/app-styling.md`.
- **Migration runner and dryrun.** Before changing `apps/api/foodable_api/migrate/`, `db/bootstrap.sql` or `scripts/migration-dryrun*`, or when `db:migrate` / `db:dryrun` / the migrations job fails, read `docs/agents/migrations.md`.
- **Data model detail.** Before touching foods, stock, food-backed meals, usuals, step mentions, drafts, plans or recipe versions, read `docs/agents/data-model.md`.

## Household data model

The api enforces it: `apps/api/CLAUDE.md` ("Household data model") has the invariants in brief, and `docs/agents/data-model.md` the full rules. In short: one `foods` row is each food's identity (`food_id` everywhere, never a parallel name), nutrition is per 100 g with null meaning unknown, quantities keep their own unit, meals snapshot their items, and every change to fridge stock writes the stock ledger.

### Migrations

Schema lives only in `db/migrations/`, applied by `bun run db:migrate` (the api's `python -m foodable_api.migrate`, which is also its Railway pre-deploy and compose's `migrate` step). Before pushing, run `bun run db:dryrun`. How the runner and the dryrun work: `docs/agents/migrations.md`.

Once a migration is on main, the migrations job treats it as applied: editing, renaming, or deleting it fails CI. A new file is `db/migrations/<14-digit timestamp>_<verb>_<object>.sql` (verb `create`, `add`, `backfill`, `drop`, `alter` or `rename`) and its timestamp is later than every migration already on main. Two open pull requests that both add a migration need the second one rebased and renumbered. A destructive statement (DROP TABLE, DROP COLUMN, TRUNCATE, ALTER COLUMN … TYPE, RENAME, SET NOT NULL, or DELETE / UPDATE without WHERE) needs a line -- foodable:contract <reason> with a non-empty reason. DROP POLICY, DROP FUNCTION, and DROP TRIGGER do not. Every new CREATE TABLE enables row level security in that same file, and grants select, insert, update, and delete on that table to service_role. A serial or identity column also grants usage and select on its sequence to service_role.

## Commands

Run them from the repo root.

- `bun run start` - Run the web (`bun run dev` regenerates tokens and the login page, and restarts on changes). It needs the api: `PORT=8000 uv run --frozen --directory apps/api --env-file ../../.env python -m foodable_api.serve` (the web's `API_URL` defaults to `http://localhost:8000`)
- `bun run test` - Run every TS test, files in parallel workers (never bare `bun test`: each workspace runs from its own folder); `bun run test apps/web/src/x.test.ts` runs one file, `--parallel=1` runs files one at a time
- `bun run api:test` - The api's pytest suite on every CPU (`bun run api:test tests/mcp` for a folder); `bun run api:lint` is ruff, ruff format and pyright
- `bun run contract:gen` - Regenerate `packages/contract` from the api's OpenAPI document; `bun run widgets:build` writes `packages/widgets/dist/`, which the api serves
- `bun run format` - Format code with `bun fmt` (4-space indentation, config in `bunfig.toml` `[fmt]`). Needs Bun 1.4.4 or newer (CI and the images pin 1.4.5); an older Bun fails with the misleading `Script not found "fmt"`
- `bun run format:check`, `bun run typecheck`, `bun run lint` - What CI runs on every PR (typecheck covers tests and `scripts/`; lint is oxlint with the repo's rules in `scripts/lint-rules/`, and a suppression needs a reason: `// oxlint-disable-next-line foodable/<rule> -- <why>`)
- `bun run check:changed` - Run the checks CI would run for the files you changed, api included (`--list` previews them, `--all` runs everything)
- `bun run db:dev` - Persistent local Postgres for development (`init`, `start`, `stop`, `status`, `url`, `migrate`)
- `bun run db:dryrun` - Apply the pending migrations to a throwaway local Postgres and check the backfill
- `bun run db:rehearse` - Dry-run what production has not applied on a copy of its data, through `railway ssh` or `--from-url -` (see `docs/self-hosting.md`)
- `bun run db:check-data` - Row count and md5 per household table, as JSON: proof the data did not change
- `bun run db:import-postgres` - Copy one migrated Postgres's `public` data (`--from`) into an empty one at the same version (`--to`, default `db:dev`; `--check-only`)
- `bun run release [patch|minor|major] [--dry-run]` - Open the release PR (see "Releases" in `CONTRIBUTING.md`)
- `bun run gen:tokens` - Write the token CSS files from `packages/tokens/src/tokens.ts`; `bun run gen:all` also regenerates the login page

The committed tree is kept `bun fmt`-clean, so `bun run format` only rewrites files you actually edited. Generated output that must not be formatted goes in `[fmt] ignorePatterns` in `bunfig.toml` (`bun fmt` also skips anything a repo `.gitignore` lists).

## Runtimes

- TypeScript runs on Bun: `bun <file>`, `bun install`, `bun run <script>` and `bunx <pkg>`, never node, npm or npx. Bun auto-loads `.env`; don't use dotenv. Prefer Bun APIs (`Bun.serve()`, `Bun.file`, `Bun.$`, `Bun.sql` in scripts). Tests use `bun:test`. Docs: `node_modules/bun-types/docs/**.mdx`.
- Python runs through uv against `apps/api/uv.lock`: `uv run --frozen --directory apps/api …`, never pip or a bare `python`. `uv run` reads no `.env`: pass variables on the command line or with `--env-file`.
