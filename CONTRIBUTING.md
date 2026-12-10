# Contributing to Foodable

Thanks for taking a look. Foodable is a personal project: one household runs it on its own deploy, and the code is open so others can self-host it or borrow from it. That shapes what fits here, so please read the first section before you write code.

## What fits

- **Welcome:** bug fixes, self-hosting fixes (Docker, reverse proxies, other hosts), MCP client compatibility, tests, docs, and small improvements to the existing pillars (fridge, groceries, nutrition, recipes, settings).
- **Ask first:** new tools, new pages, schema changes, and new dependencies. Open an issue describing the problem before writing the code. A short "would you take this?" saves both of us a rejected PR.
- **Out of scope:** multi-tenant or hosted-service features, a public marketing site, translations and locale switchers (the app is English only), analytics or tracking beyond the existing `tool_analytics` table, and theming beyond the one accent.

## Getting set up

You need [Bun](https://bun.sh) (CI uses the version pinned in `.github/workflows/ci.yml`), [uv](https://docs.astral.sh/uv/) for the Python api, and Postgres. `bun run db:dev init` starts a local cluster for you (it needs `initdb` on your `PATH` or `PG_BIN` set, as the api's tests do); `docker compose -f deploy/compose.yml up --build` is the alternative.

```bash
git clone https://github.com/MrF1ow/foodable.git
cd foodable
bun install
uv sync --directory apps/api  # the api's Python environment
cp .env.example .env          # fill in DATABASE_URL and OAuth values
bun run generate-oauth-creds  # prints OAuth and session secrets for .env
bun run db:dev init           # local Postgres on :54330, migrated; prints DATABASE_URL
bun run gen:all               # generated login page and token CSS
bun run widgets:build         # the chat widgets the api serves
# the api, in a terminal of its own:
PORT=8000 uv run --frozen --directory apps/api --env-file ../../.env python -m foodable_api.serve
bun run dev                   # the web, http://localhost:8080
```

On Windows, enable symlink support so shared agent docs materialize after a later change adds them:

```bash
git config core.symlinks true
```

Then re-clone or refresh the worktree. The repo will link [AGENTS.md](AGENTS.md) and the skill stubs under [.agents/skills](.agents/skills); without symlinks those paths stay empty files.

[`docs/self-hosting.md`](docs/self-hosting.md) covers environment variables, the first-user flow, and connecting an MCP client. `bun run inspect` opens the MCP Inspector, and `bun run harness` previews the in-chat widgets without a real client.

## Before you open a PR

Run what CI runs. A PR that fails any of these can't merge:

```bash
bun run gen:all         # regenerate login HTML and tokens
bun run check:changed   # what CI's check job runs for your changes
```

`check:changed` picks format (`bun fmt` with the 4-space indent from `bunfig.toml`; `bun run format` fixes it, and it needs Bun 1.4.4 or newer, since an older Bun fails with the misleading `Script not found "fmt"`), `bun run lint` (oxlint with the repo's rules in `scripts/lint-rules/`), `bun run typecheck` (the whole project), the tests that import what you changed, and migration safety plus `bun run db:dryrun` when you touched `db/migrations/`. `--list` shows the plan and `--all` runs everything. A push to `main` runs every check, listed directly in `ci.yml`.

### Policy checks

Three CI jobs enforce the repo's own rules, and one required check, **policy**, sums them up. They run from `main`, never from your branch, and read your PR through the GitHub API:

- **PR conventions and migration safety** (`scripts/conventions/policy.ts`): the title, branch name, body sections and blast level, and the rules for `db/migrations/` files. Check the conventions locally with `bun run pr:check body.md [--title "<title>"]`; without `--title` it uses the open PR's title, else the latest commit's subject, and prints which.
- **skill-drift:** a skill lists the files it describes in its frontmatter `watches:`. A PR that changes a watched file without touching that skill's folder fails; update the skill (or its `watches:`) in the same PR. An entry can name one top-level JSON key (`package.json#scripts`): it then counts only when that key differs between your branch point and your head, so a version bump or a dependency update does not trigger it. `bun run scripts/conventions/skill-drift.ts` checks your working tree.
- **agent-context-budget:** `CLAUDE.md` and each `.claude/skills/<name>` folder have a size baseline in `.github/agent-context-budget.json`. A PR that grows one past it, or adds a skill folder, fails unless it carries the `agent-context-increase` label, and with the label it must also commit a regenerated baseline (`bun run scripts/conventions/context-budget.ts --write`, which counts tracked files only), or the next PR would start from the old sizes.

Because main's copy does the judging, a PR that edits these scripts (`scripts/conventions/`, `scripts/migration-safety*`, `scripts/data-api-grants.ts`, the budget file, `policy.yml`, the skills) is still held to the old rules, and its edit takes effect after it merges. The policy job lists such files in its log. **policy** is the check a PR cannot change: it never checks out or runs the PR's code. The `migrations` job in `ci.yml` also runs the safety rules from the base branch's copy (with the base's `bunfig.toml`, so a PR's `preload` cannot touch it), but that is defence in depth, since `pull_request` runs the PR's own `ci.yml` and a PR can edit that job.

When every required check is green, a PR merges without a review or a label (the budget label above only matters when a PR grows the agent context).

## How the code is laid out

[`CLAUDE.md`](CLAUDE.md) is the map of the codebase and its invariants, with subsystem detail in [`docs/agents/`](docs/agents/) and one `CLAUDE.md` per app. It's written for AI coding agents but works just as well for people. The short version:

- `apps/api/` is the Python api (FastAPI `/api/v1` and FastMCP `/mcp`): the only process that opens the database. Each domain is a package under `apps/api/foodable_api/domains/` with `schemas.py`, `service.py` (the rules), `repository.py` (SQL), and thin `routes.py` and `tools.py`; what every domain shares is in `apps/api/foodable_api/core/`. Its tests are `apps/api/tests/` (`bun run api:test`, `bun run api:lint`).
- `apps/web/` is the household web app (Bun, Hono routes, server-rendered pages, plain browser JS). It reads and writes everything through the api with the generated client in `packages/contract/`; it runs, and its tests run, with that folder as the working directory, which the root scripts take care of. Run its tests with `bun run test`, never a bare `bun test`.
- `packages/widgets/` holds the in-chat widget sources, built by `bun run widgets:build`; `packages/tokens/` the design tokens and brand.
- `deploy/` holds the images, the Caddyfile, the reference `compose.yml` and the Railway config; `db/`, `docs/` and the repo tooling in `scripts/` stay at the root.

The rules that come up most in review:

- **The api decides, the web renders.** A rule, permission check or computed value belongs in the domain's `service.py`, with a test under `apps/api/tests/domains/<name>/`. MCP tools and api routes only parse input, call the service and format the result; the web shows what the api answers.
- **Small PRs.** One change per PR. Moving files and changing behaviour go in separate PRs.
- **Changing MCP tools.** The tool list is held to the TS server's recording (the snapshot and `TOOL_ORDER`, `test_snapshot.py`'s counts and size budget, `test_entry.py`, the parity goldens and lists, and the web's parity tests), the recorder is gone, and goldens are never hand-edited. So adding, renaming or removing a tool starts with the owner's decision on how it is tested: [`docs/agents/mcp-server.md`](docs/agents/mcp-server.md) ("Adding, renaming or removing a tool") has the question to ask, every file to change and how to check. Tools that render a widget must return `structuredContent` on every path.
- **Changing an api route.** Run `bun run contract:gen` and commit `packages/contract/` with it; CI's `contract:check` fails when the generated client is stale.
- **Generated files are not hand-edited.** `apps/web/public/login.html`, `packages/widgets/src/shared/tokens.css`, `apps/web/public/app/brand.css`, the brand icons and `packages/contract/` each come from a script. Edit the source and regenerate.
- **The UI uses shared components.** Pages build their chrome from the `fd-` components in `apps/web/src/web/components/v2/` (see `docs/agents/app-styling.md`). Don't hand-write sheets, rows or banners.

## Naming

One convention for every name in the repo. `scripts/conventions/naming.test.ts` enforces the file, folder and test rules on every tracked path, and the rest are checked where they are written (the migration verb by `migration-safety`, API and error names by the api's own tests). Files already on `main` keep their names; the test lists each such exception with its reason.

| What                                                         | Convention                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| ------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Folders, TypeScript and JavaScript files, widget files, docs | kebab-case. Well-known files keep their names: `README.md`, `CLAUDE.md`, `CONTRIBUTING.md`, `SECURITY_MODEL.md`, `SKILL.md`, `Dockerfile*`, `Caddyfile`.                                                                                                                                                                                                                                                                                                                                                                |
| TypeScript tests                                             | Beside the file as `<name>.test.ts`, or `<name>.db.test.ts` when it needs a database.                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| Python packages and files                                    | snake_case. A private module has one leading underscore (`_sql.py`, tested by `test_sql.py`). Tests mirror the path as `tests/<path>/test_<name>.py`, except where they test no one module: `tests/mcp/` and `tests/parity/` (black-box over HTTP), `tests/support/` (shared harness), `tests/fixtures/` and the other recorded data, and `conftest.py`. A domain package holds only `schemas.py`, `service.py`, `repository.py`, `routes.py`, `tools.py` and `jobs.py`. Names inside the code follow ruff's `N` rules. |
| Migrations                                                   | `db/migrations/<YYYYMMDDHHMMSS>_<verb>_<object>.sql`, the verb one of `create`, `add`, `backfill`, `drop`, `alter`, `rename`. Files already on `main` keep their names.                                                                                                                                                                                                                                                                                                                                                 |
| Tables and columns                                           | Tables are plural snake_case. Columns are snake_case: `<thing>_id` for keys, `_at` for timestamps, `is_` or `has_` for booleans.                                                                                                                                                                                                                                                                                                                                                                                        |
| API                                                          | Paths are `/api/v1/<domain>/<resources>`, kebab-case and plural. An operationId is `<domain>_<verb>_<resource>`.                                                                                                                                                                                                                                                                                                                                                                                                        |
| JSON fields, MCP tool names, error codes                     | snake_case. A tool name is `verb_noun`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| Feature flags, job names                                     | kebab-case.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| Environment variables                                        | UPPER_SNAKE.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |

## Database migrations

Migrations are the part most likely to hurt a running household, so they get the most scrutiny.

- Schema lives only in `db/migrations/`. Name files `YYYYMMDDHHMMSS_<verb>_<object>.sql` (the verb one of `create`, `add`, `backfill`, `drop`, `alter`, `rename`; see [Naming](#naming)), timestamped after the newest existing one. The api's runner (`python -m foodable_api.migrate`; locally `bun run db:migrate`, which needs uv) applies them in order and records each version in `foodable_migrations.schema_migrations`; [docs/self-hosting.md](docs/self-hosting.md#how-migrations-work) explains the runner.
- **Never edit a migration that has been merged.** Once a migration is on `main`, deploys treat it as applied. Write a new file instead.
- **Expand, backfill, switch, contract.** Add new columns or tables first, backfill them, move the code over, and only drop the old shape in a later migration. One migration never both destroys data and backfills.
- **Destructive statements** (`DROP TABLE`, `DROP COLUMN`, `TRUNCATE`, column type changes, renames) need a SQL comment on the same migration: `-- foodable:contract <reason>` with a non-empty reason. `DROP POLICY`, `DROP FUNCTION`, and `DROP TRIGGER` do not need the marker. The PR **Contracts** section must explain why the change is safe.
- **Every new table** gets `household_id` and row-level security, with the same policy shape as the existing tables.
- Run `bun run db:dryrun` before opening the PR. It applies the pending migrations to a throwaway local Postgres, checks the backfill, and checks that a re-run is a no-op. Set `PG_BIN` if `initdb` isn't on your `PATH`.

## Branches and commit titles

Branch from `main` and open the PR against `main`. PRs are squash-merged, so the PR title becomes the commit message on `main`.

**Branch name:** `<type>/<scope>-<slug>` — for example `feat/fridge-show-expiry`. The slug is lowercase words separated by hyphens.

**Exceptions** (no `<scope>-<slug>` rule): `dependabot/`, `revert-`, `usability/`, `spike/`, `cursor/`.

**PR title:** `<type>(<scope>)[!]: <subject>`

- **type** — one of:
    - `feat`
    - `fix`
    - `refactor`
    - `perf`
    - `docs`
    - `test`
    - `ci`
    - `build`
    - `chore`
    - `revert`
- **scope** — one of:
    - `nutrition`
    - `fridge`
    - `grocery`
    - `recipes`
    - `settings`
    - `foods`
    - `household`
    - `mcp`
    - `widgets`
    - `web`
    - `auth`
    - `db`
    - `import`
    - `export`
    - `brand`
    - `deps`
    - `repo`
- **!** — optional; marks a breaking MCP or API contract change.
- **subject** — imperative, lower case, no trailing period. The full title must be at most 72 characters.

Example: `fix(fridge): ignore expired lines in grocery sync`.

## Releases

The household's deploy ships `main` by hand (`deploy/railway/cutover.md`), so a release is not what ships code. It marks a point on `main` that a self-hosted deploy can safely update to.

- **Cut one** with `bun run release` on an up-to-date `main`. It reads the labels on the PRs merged since the last tag, suggests a level, bumps `version` in `package.json` on a `chore/repo-release-<version>` branch, and opens `chore(repo): release <version>` listing those PRs. Pass `patch`, `minor` or `major` to override the suggestion, and `--dry-run` to see the PR without opening it. When the PR merges, the **Release** workflow tags the commit `v<version>` and publishes a GitHub release.
- **Level:** while the version is `0.y.z`, a `breaking` PR, a contract migration or a feature that touches the product (any area besides `repo`, `docs`, `test` and `deps`) bumps the minor version, and anything else bumps the patch version. Major is never suggested: going to `1.0.0` is a deliberate call. From then on, breaking changes and contract migrations suggest major.
- **Notes** are generated from PR titles and grouped by the labels CI already applies. Breaking changes and contract migrations come first because they are what a forker has to read before updating.
- **Don't cut one** in the middle of an expand → contract sequence. Release once the code that reads the new shape has merged.

If the workflow failed or the tag is missing, run it again from the Actions tab (**Release → Run workflow**). It does nothing when the current version already has a release.

## Blast radius

Every PR declares how risky the change is. In the **Blast radius** section, set **Level** to `low`, `medium`, or `high`. That level must be at least the **floor** from the files you touch; declaring lower than the floor fails CI.

The floor comes from path rules (see `scripts/conventions/`). In short:

| Floor      | Examples                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| ---------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **high**   | `db/`, `deploy/`, `apps/api/foodable_api/core/`, the api's `pyproject.toml`, `uv.lock`, `main.py` and `serve.py`, the MCP snapshot, the web's api client (`apps/web/src/web/api.ts`, `api-handoff.ts`, `middleware.ts`), `.github/workflows/`, `.github/rulesets/`, `.github/CODEOWNERS`, `scripts/conventions/`, `scripts/migration-safety/`, `scripts/migration-dryrun/`, `scripts/db-rehearse*`, `scripts/db-check-data*`, `package.json` (the root's and those in `apps/web/`, `packages/contract/` and `packages/tokens/`; `packages/widgets/package.json` goes with the widgets area), and what decides what green means: `scripts/check-changed.ts`, `scripts/typecheck.ts`, `scripts/test.ts`, `scripts/lint-rules/`, `.oxlintrc.json`, `.claude/settings.json`, `.flow/profile.yaml`, `.github/agent-context-budget.json` |
| **medium** | Each product area (`fridge`, `grocery`, `nutrition`, …) spans its `apps/web/src/web/` routes and pages; the rest of `apps/api/foodable_api/` (domains, registry), the parity data, `packages/widgets/` and `packages/contract/` are their own areas; `bun.lock` counts as `deps`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| **low**    | Docs, copy, and other paths not mapped to a pillar                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |

If a PR touches two different **medium** areas (for example fridge and grocery), the floor becomes **high** even when no single path is in the high table.

Also set **Rollback** to `revert-safe`, `needs a follow-up migration`, or `needs a data fix`.

## Pull request template

Use the template GitHub fills in. Required sections:

| Section          | Notes                                                                                                                                                            |
| ---------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Summary**      | What changed and why                                                                                                                                             |
| **Blast radius** | **Level** and **Rollback** (plus **Affects** / **What could break** when helpful)                                                                                |
| **Changes**      | Bullet list                                                                                                                                                      |
| **Migrations**   | Describe migration work, or `None.` Must **not** be `None` when any file under `db/migrations/` changes                                                          |
| **Contracts**    | Breaking changes, snapshot updates, or `None.` Must **not** be `None` when the title contains `!` or `apps/api/tests/snapshots/tools-list.snapshot.json` changes |
| **Testing**      | Commands run and anything checked by hand                                                                                                                        |
| **Links**        | `Closes #…` when applicable                                                                                                                                      |

Include screenshots for UI changes (`bun run preview:app --shots` takes them). Link the issue the PR closes when there is one.

AI-assisted contributions are fine. You are still responsible for the code: read it, run it, and make sure the tests mean something.

## Collaborators

If you are invited to the repository, you receive **Write** access, not Admin. Merging waits for a review from [@MrF1ow](https://github.com/MrF1ow).

## Reporting bugs and security issues

Open a GitHub issue for bugs (use the bug template). Include your host (Railway, Docker Compose, or a checkout running the api and the web), the MCP client you used, and the steps to reproduce. Do not include tokens, secrets, or personal food data.

**Don't report security vulnerabilities in public issues.** See [SECURITY.md](SECURITY.md) for private reporting.

## License

By contributing, you agree that your contributions are licensed under the [MIT License](LICENSE), the same license as the rest of the project.
