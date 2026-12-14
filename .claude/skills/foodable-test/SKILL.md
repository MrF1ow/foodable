---
name: foodable-test
description: Run, start, verify, test, preview or screenshot Foodable safely - isolated local stack, which verification tool fits which change, and what never to touch. Use before running the server, tests, check:nav, previews, the widget harness or e2e.
updated: "a811a175633259b561ba44d5a801755819dabe2c"
watches:
    - package.json#scripts
    - apps/web/package.json#scripts
    - packages/tokens/package.json#scripts
    - packages/contract/package.json#scripts
    - packages/widgets/package.json#scripts
    - deploy/compose.yml
    - deploy/Dockerfile.{api,web,caddy}
    - .env.example
    - apps/web/scripts/{dev-db,e2e-agent,app-preview,widget-harness}.ts
    - apps/web/scripts/nav-check*.ts
    - apps/web/src/index.ts
    - scripts/lib/pg/**
---

# Foodable: run and verify safely

## Rules first

- Bun loads `.env` itself and a real one can hold production secrets. Pass every variable on the command line (it beats `.env`) and start the server with `bun --no-env-file`. `bun --no-env-file run <script>` does **not** reach the inner `bun`: use it only on `bun <file>`.
- `bun run db:dev` defaults to the user's own dev database (~/.local/share/foodable/pg, run by `foodable-db.service`). `db:dev stop` would stop it and `init` would migrate it, unguarded. **Always** set `FOODABLE_PG_DIR` and `FOODABLE_PG_PORT` first (below), or run only `status` or `url`. `db:dev` reads only those two (plus `PG_BIN`), never `DATABASE_URL`, so safe under `bun run`.

## Isolated stack

Shell variables do not survive tool calls: begin **every** block with `STACK=<path from the first block>; . "$STACK/env"`. `init` makes, starts and migrates the cluster.

```bash
free_port() { bun -e 'const s=Bun.listen({hostname:"127.0.0.1",port:0,socket:{open(){},data(){}}});console.log(s.port);s.stop(true)'; }
STACK=$(mktemp -d); echo "STACK=$STACK"
{ echo "export FOODABLE_PG_DIR=$STACK/pg"
  echo "export FOODABLE_PG_PORT=$(free_port)"
  echo "export API_PORT=$(free_port)"
  echo "export APP_PORT=$(free_port)"; } > "$STACK/env"
. "$STACK/env"
bun run db:dev init        # needs initdb (PATH or PG_BIN=<bin dir>) and uv
```

The web reads every page, form and JSON route from the Python api (`API_URL`) and serves no `/mcp`, so start the api first. Without `API_URL` and a running api every app page is the error page. Run `bun run widgets:build` once first if anything will read a widget (the api serves `packages/widgets/dist`; a missing build fails only that read). From `apps/api`, every variable on the command line (`uv run` reads no `.env`):

```bash
. "$STACK/env"; DB="$(bun run db:dev url | tail -1)"; cd apps/api
DATABASE_URL="$DB" PORT="$API_PORT" APP_ENV=local \
OAUTH_CLIENT_ID=test-client OAUTH_CLIENT_SECRET=test-secret \
SESSION_SECRET=throwaway-session-secret-0123456789abcdef \
OFF_USER_AGENT="Foodable (test@example.invalid)" \
  uv run --frozen python -m foodable_api.serve > "$STACK/api.log" 2>&1 &
echo $! > "$STACK/api.pid"
for i in $(seq 60); do curl -sf "http://127.0.0.1:$API_PORT/healthz" >/dev/null && break; sleep 0.5; done
```

Then the web from `apps/web` (it reads `./src`, `./public`; it opens no database and holds no secret, so it needs only `API_URL`). A fresh worktree needs `bun run gen:all` first (`login.html` is generated):

```bash
. "$STACK/env"; cd apps/web
PORT="$APP_PORT" \
API_URL="http://127.0.0.1:$API_PORT" \
  bun --no-env-file src/index.ts > "$STACK/server.log" 2>&1 &
echo $! > "$STACK/server.pid"
for i in $(seq 40); do curl -sf "http://127.0.0.1:$APP_PORT/health" >/dev/null && break; sleep 0.5; done
curl -s -o /dev/null -w "%{http_code}\n" "http://127.0.0.1:$APP_PORT/"   # 200 = sign-in page
```

Sign in through the page: it carries a `session_id`; `POST /approve` with `session_id`, `email`, `password` (sign-up under `FOODABLE_SIGNUP_POLICY=open` on the api, or the first person) answers 303 with `nm_session`, then `POST /create-household` with `household_name`, `display_name`. The web hands the OAuth paths to the api (`apps/web/src/web/api-handoff.ts`) and keeps no session. An agent's OAuth sign-in needs one origin: use the compose stack, or the household token on the bare api's `/mcp`.

For row level security, give `foodable_app` a throwaway password (`psql`) and pass the api its `DATABASE_APP_URL`.

Both bind `0.0.0.0`/`::` (LAN): keep runs short. The first sign-up is the owner (`docs/self-hosting.md`).

A local stack has no Open Food Facts rows. Barcode and name lookups say the product database is still loading until a production api (`APP_ENV=production`, jobs on) has filled the copy. A parity run is the exception: set `FOODABLE_PARITY_RUN=1` and `FOODABLE_PARITY_OFF_DIR` to a folder of fixture `product-<digits>.json` and `search.json` files, and the api loads those into the copy at startup. Do not download a real Open Food Facts dump for a test or a local stack.

**The compose stack** (`deploy/compose.yml`: Postgres, migrate, api, web, Caddy on one origin) is the Caddy-fronted end-to-end and latency check. Throwaway project, free port, env file in scratch (never `deploy/.env`): `docker compose -p <unique> --env-file <scratch>/env -f deploy/compose.yml up --build -d --wait`, the env holding `DATABASE_PASSWORD` (letters and digits), `OAUTH_CLIENT_ID`, `OAUTH_CLIENT_SECRET`, `SESSION_SECRET`, `OFF_USER_AGENT`, `FOODABLE_PORT` and `FOODABLE_VERSION=test-<unique>` (builds take that tag; `latest` would replace a pulled release). After: `… down -v`, then `docker image rm` those three tags. Never prune.

Not `bun run dev`/`start`: `dev` runs `gen:all` (rewrites tracked files: only in a fresh worktree or after login/token changes) and `--watch`; its inner `bun` loads `.env`.

Stop:

```bash
kill "$(cat "$STACK/server.pid")" "$(cat "$STACK/api.pid")"
bun run db:dev stop     # only the cluster in $FOODABLE_PG_DIR
bun run db:dev status   # "stopped", exit 1
```

## Which tool fits which change

- **The api:** `bun run api:test [tests/<path>] [-k <name>]` (pytest on every CPU, about 2.5 min whole) and `bun run api:lint` (ruff, ruff format, pyright). Database tests make throwaway clusters (`apps/api/tests/support/pg.py`): `initdb` on `PATH` or `PG_BIN`; the replay tests need `bun` on `PATH`. `bun run api:test tests/parity/test_parity.py -k "water or weight"` replays recorded calls in both eras (about 2 min whole). In a fresh worktree without its own venv, `uv run` builds one; reuse a checkout's instead: `cd apps/api && PYTHONPATH="$PWD" <checkout>/apps/api/.venv/bin/python -m pytest …`.
- **Web logic:** `bun run test <repo path>`, never bare `bun test` (wrong cwd); files run in parallel workers, `--parallel=1` runs them one at a time.
- **The web against a database:** `bun run test <file>` for `apps/web/tests/db/*.db.test.ts` (`describeDb`, the real api beside it). One Postgres a run, in `~/.cache/foodable/pg-test` (`FOODABLE_PG_TEST_DIR`), not `db:dev`; each file gets a migrated copy as `foodable_app`. Needs `initdb` (PATH or `PG_BIN`), else skipped. Fixtures: `seedHousehold` (owner agent switch On), `seedMember` (Off). Page loads sync `notifications` through the api.
- **Web pages, nav, Turbo, theme chrome:** `CHROME_BIN=/usr/bin/chromium bun run check:nav` (it fails without `CHROME_BIN`). Ports :4791, :9223 ("harness crashed" = port held). No DB: `apps/web/scripts/nav-check-fixture.ts` keys pages by path, query, flags on, POSTs 303 back. Settings › Flags is `/settings/flags`. Recipe: `?member=base|u-mia`, `?role=member`; draft: `/recipes/r-draft`, `?imported=1` after import. Public: `/login-test?state=invite|connect|error`, `/create-household`, `/gate-*`, `/s/{recipe,list}-test` (`?share=off`: 404). Swipe, Saved's select mode, Top bar focus: touch.
- **Flicker:** `bun apps/web/scripts/flicker-check.ts --base http://<tailscale ip -4>:$APP_PORT` on an isolated stack: remote browserless Chromium, 390 px, both themes.
- **App look:** `bun run preview:app --shots [--only=<name prefix>]`: `-390.png`/`-1440.png` per page in apps/web/tmp/app-preview. Log and Cooked it sheets: `--only=recipe-log`, `--only=recipe-cook`. Without it: serves :4787 (`PREVIEW_PORT`), pages `/<name>-<light|dark>.html`; clock, caret pinned.
- **No visual change:** `flock ~/.cache/foodable/shots.lock nice -n 10 bun apps/web/scripts/preview-diff.ts` (`--base`, `--reuse-base`, `--no-cache`); exit 1 on diff. Caches in `~/.cache/foodable/{preview-diff,magick-tmp}`.
- **WebKit:** WPE `MiniBrowser` needs a wrapper exporting `WEBKIT_EXEC_PATH`, `WEBKIT_INJECTED_BUNDLE_PATH`, `WEBKIT_INSPECTOR_RESOURCES_PATH`, `WEBKIT_FORCE_COMPLEX_TEXT=1` and `LD_LIBRARY_PATH` (its `lib`, `sys/lib`, ICU 74).
- **Barcode scans** hit live Open Food Facts (tests stub it); `barcode-camera` off: check:nav fixture pages take `?camera=off`, a real stack `FOODABLE_FLAGS=barcode-camera:off` on the api; `*-camera-off` previews.
- **A flag for one run:** an isolated stack has each flag's fallback (kill switches on, `mcp-share-links` off). The api evaluates every flag, so put `FOODABLE_FLAGS=<flag>:all` (on) or `<flag>:off` (off) on the **api's** command line (`internal`, lists); the web reads flags from the api. It beats the owner's Settings › Flags value for the flags it lists (the page shows such a flag held, "Set by the environment", and keeps the owner's row). Or switch the flag as the owner in Settings › Flags (`/settings/flags`), which needs no restart.
- **Chat widgets:** background `bun run harness` (:8787, or `HARNESS_PORT`); `/host?widget=<key>&theme=dark`, plus `&state=` for product-score `full|partial|none`, restock-nudge `costco|stores|onlist|empty`; `attention` paints a populated inbox. CDP eval inside the widget iframe needs Chromium `--disable-site-isolation-trials`.
- **Web forms against the real api:** `real-api-*.db.test.ts` (`describeDb`) start the api with `startRealApi`, which runs `uv run --frozen --project <copy>/apps/api`: that re-syncs the venv the copy's `apps/api` points at. A copy (QA worktree, archive) that links the checkout's `.venv` rewrites the checkout's editable install; give the copy its own venv, or a `uv` shim on `PATH` that runs a venv's python.
- **App-wide middleware (body limit, CORS):** import `app` from `apps/web/src/index.ts`.
- **MCP tools and both protocol eras:** `bun run api:test tests/mcp` drives both eras in-process.
- **MCP end to end through a real agent:** `bun run e2e:agent --list`, then `--only <ids>`; only when asked.
- **Parity goldens:** `parity:record` and `parity:fixtures` refuse (the TS server they asked is gone); the recorded MCP answers replay in `bun run api:test tests/parity`. There are no page goldens: pages are checked with `check:nav`, the previews and e2e.
- **Migrations:** `bun run db:dryrun` (throwaway Postgres; needs `initdb`, `uv`) applies the files with the Python runner (`apps/api`); `db:dev migrate` runs it on the dev DB. Not `bun run db:migrate`: it reads `.env`'s `DATABASE_URL`.
- **Data unchanged:** `printf '%s' "$URL" | bun run db:check-data --url -` (the isolated URL on stdin: `bun run` echoes its arguments, password included) prints each household table's row count and md5 as JSON; two runs on the same data `diff` empty.
- **Types, lint, format:** `bun run typecheck`, `lint`, `format[:check]`. `bun fmt` needs Bun ≥ 1.4.4 (CI: 1.4.5); local: `$(mise where bun@1.4.4)/bin` first on PATH.

`e2e:agent` drives the Grok CLI against a live stack and snapshots, then **restores over**, the database. It needs `E2E_DB_URL` (no `.env` fallback): **set `E2E_DB_URL=<isolated URL>` and `E2E_SERVER=http://127.0.0.1:$APP_PORT`** (the web, which it checks at `/health`; default: the user's `:8080`). Grok must be signed into an MCP server named `foodable` (`E2E_MCP_NAME`) at the **api's** `/mcp`: `http://127.0.0.1:$API_PORT/mcp`, or `<origin>/mcp` on the compose stack (the web has no `/mcp`; there it is a 404). If that is the user's server, stop and ask. The scenarios need two members: sign up the owner, create the household, add a member in Settings › Household, sign Grok in. Snapshots need `pg_dump`, `psql` (`PG_BIN`).

## Never touch

- Production data: Railway Postgres is internal-only; `bun run db:rehearse` only when asked, no `railway ssh` of your own.
- `.env` and its values (never print, copy or commit; use throwaway secrets). `deploy/compose.yml` only with a throwaway project name (`-p`), throwaway variables and free ports, then `down -v`.
- `Foodable Design.figcraft`: read-only, never edit or save.
- The user's dev server and database (:8080, :54330) and `foodable*.service` units: never use, kill, restart.
- `main` and the rulesets.

## When this skill is out of date

Change a watched file and update this skill in the same PR, or `bun scripts/conventions/skill-drift.ts` fails. Skills and CLAUDE.md have a size cap (`context-budget.ts`, same folder).
