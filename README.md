# Foodable

Foodable is a self-hosted MCP platform for one household. People use it through their AI agents and a small web app. It is personal and open source. It is not a public hosted service.

The goal is one cohesive system. Buying, storing, cooking, and eating are steps of one loop, not four separate trackers.

## Five pillars

| Pillar        | What it is                                                                 |
| ------------- | -------------------------------------------------------------------------- |
| **Fridge**    | What is in the house, by location, with quantity                           |
| **Groceries** | The shopping list, already-have against the fridge, store and person rules |
| **Nutrition** | Meals, water, weight, goals, trends, and CSV import from other apps        |
| **Recipes**   | Household recipes, portions, and remainder lines onto the grocery list     |
| **Settings**  | Household members, appearance, timezone, and shared preferences            |

Every pillar is meant to refer to the same foods. That shared catalog is the household `foods` table: fridge items, grocery lines, recipe ingredients and food-backed meals all point at it, and the stock ledger ties putting groceries away, cooking and eating back to the fridge.

## Self-hosting

Easiest path: open this repo in your AI agent and say _"Read `.claude/skills/foodable-setup/SKILL.md` and walk me through setting up Foodable."_ It asks what accounts you have (GitHub, Railway, optionally Cloudflare), runs the commands it can, and tells you what to click for the rest.

This is a single-household deploy of three processes on one Postgres: the api (`apps/api`, Python: `/api/v1`, `/mcp`, sign-in, jobs, migrations), the web (`apps/web`, Bun: the household pages, which read everything through the api) and Caddy (`deploy/Caddyfile`), which serves both on one origin. `deploy/compose.yml` runs them all:

```bash
docker compose -f deploy/compose.yml up --build   # variables from the shell or deploy/.env
```

From a checkout, without Docker (needs Bun, [uv](https://docs.astral.sh/uv/) and Postgres):

```bash
git clone https://github.com/MrF1ow/foodable.git
cd foodable
bun install
uv sync --directory apps/api   # the api's Python environment
bun run db:dev init            # optional: local Postgres on :54330, prints DATABASE_URL
cp .env.example .env           # fill in DATABASE_URL and OAuth values
bun run db:migrate             # applies db/migrations/ with the api's runner (needs uv)
bun run gen:all                # generated login page and token CSS
bun run widgets:build          # the chat widgets the api serves
# the api, in a terminal of its own:
PORT=8000 uv run --frozen --directory apps/api --env-file ../../.env python -m foodable_api.serve
bun run start                  # the web, http://localhost:8080
```

`bun run generate-oauth-creds` prints `OAUTH_CLIENT_ID`, `OAUTH_CLIENT_SECRET`, and `SESSION_SECRET` (signs export links). A production api downloads the Open Food Facts copy with `OFF_USER_AGENT` in the form `Foodable (you@example.com)`. `OFF_REGION` chooses `us` (the default, about 1.7 GB on disk; see [Disk space](docs/self-hosting.md#disk-space)), `europe` or `all`.

The deploy runs on [Railway](docs/self-hosting.md#railway) as three services (caddy, api, web) beside Railway Postgres, declared in `deploy/railway/railway.ts` and deployed by hand with `railway up` (`deploy/railway/cutover.md`); the api runs `python -m foodable_api.migrate` as its pre-deploy command. What to check around a deploy is [docs/deploy-checklist.md](docs/deploy-checklist.md).

## Docs

| Doc                                                  | What it is                                                                                            |
| ---------------------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| [docs/self-hosting.md](docs/self-hosting.md)         | Services, environment, Postgres and migrations, Compose, Railway, Cloudflare, and the first-user flow |
| [docs/deploy-checklist.md](docs/deploy-checklist.md) | What to check before and after a production deploy, and the upgrade note for checkouts                |
| [CONTRIBUTING.md](CONTRIBUTING.md)                   | What fits in the repo, and how to open a pull request                                                 |

## Connecting an agent

Point any MCP client at your own `/mcp` URL, for example `https://your-host/mcp`.

On Claude.ai: Customize → Connectors → + → Add custom connector → name it Foodable → paste the URL → Connect. Sign in with the household account. Data stays on your deploy.

The login page is the OAuth screen at `/authorize` (and `/` when you are signed out). There is no public marketing site.

```bash
bun run dev             # the web: regenerates login HTML, then watches apps/web/src/
bun run test            # the TypeScript tests
bun run api:test        # the api's tests (pytest; needs initdb)
bun run api:lint        # ruff and pyright on the api
bun run check:changed   # the CI checks for what you changed (--all for everything)
bun run typecheck       # typecheck the whole project, tests and scripts included
bun run lint            # oxlint with the repo's own rules
bun run format          # bun fmt, 4-space indent (needs Bun 1.4.4 or newer)
```

The login page `apps/web/public/login.html` is generated. After editing `apps/web/src/copy/login.ts` or `apps/web/scripts/site-partials.ts`, run `bun run gen:all`.

## Forked from nutrition-mcp

Foodable is a fork of [akutishevsky/nutrition-mcp](https://github.com/akutishevsky/nutrition-mcp). The original is a hosted nutrition MCP server. This fork keeps that nutrition work and is turning it into a household food platform.

## License

[MIT](LICENSE)
