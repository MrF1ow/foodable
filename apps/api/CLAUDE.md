# apps/api

The Python api: FastAPI `/api/v1` and FastMCP `/mcp` over one Postgres. It owns the household's data, sign-in and sessions, OAuth, every permission decision, the agent guard, feature flags, the background jobs and the migration runner. The root `CLAUDE.md` rules apply here too; this file adds what is specific to the api.

Python 3.14, uv, `uv.lock`. Run everything from the repo root through the root scripts (`bun run api:test`, `bun run api:lint`), or from here with `uv run --frozen …`. `uv run` reads no `.env`: pass variables on the command line or with `--env-file ../../.env`.

## Layout

- `foodable_api/main.py`: `create_app()`, the FastAPI app with every domain's router, the MCP routes (`/mcp`, added to the root app, not mounted), the OAuth and discovery routes at the root, and the lifespan (pools, flag overlay, jobs). `serve.py` is the process (`python -m foodable_api.serve`: uvicorn on `::` and `PORT`, default 8080).
- `foodable_api/registry.py`: `DOMAINS`, the one list that wires a domain's router, tools, jobs and person-removal hook. Adding or removing a domain is one package plus one line here.
- `foodable_api/domains/<name>/`: one package per domain (`profile`, `settings`, `goals`, `water`, `weight`, `rules`, `household`, `foods`, `kitchen`, `recipes`, `nutrition`, `notices`, `agent`, `flags`, and `views` for the composite page reads), each with only `schemas.py` (pydantic models and the recorded tool specs), `service.py` (every rule, permission check and orchestration; takes the actor), `repository.py` (SQL only), `routes.py` and `tools.py` (thin adapters), and optional `jobs.py`. A domain imports another domain's service, never its `repository` or `jobs`: `tests/core/test_naming.py` fails a new one. Six repository reads that predate the rule (`foods`, `kitchen` and `recipes` reading `household`, `foods` or `rules`) are grandfathered in its `GRANDFATHERED`, which only shrinks.
- `foodable_api/core/`: what every domain shares, written once. `config.py` (the environment, read once at boot), `errors.py` (the error registry), `db.py` (pools, `run`, advisory locks), `actor.py`, `auth/` (passwords, site sessions, OAuth, the bearer, the viewer, discovery), `permissions.py` (`can`, `TOOL_ACTIONS`), `guard.py`, `notify.py`, `flags.py`, `jobs.py`, `rate_limit.py`, `client_ip.py`, `origin.py`, `http.py` (headers, CORS, body limit, access log), `health.py`, `analytics.py`, `mcp*.py` and `tool_context.py` (the MCP surface), `clock.py` and `ids.py` (the seams), and the JavaScript-compatibility modules (`js_number.py`, `js_date.py`, `js_text.py`, `tz.py`, `zod.py`).
- `foodable_api/migrate/`: the migration runner (`python -m foodable_api.migrate`). `cli/` holds operator commands (`python -m foodable_api.cli merge-duplicate-foods`, `bun run foods:merge-duplicates`). `openapi.py` prints the contract for `bun run contract:gen`.
- `tests/` mirrors the package: `tests/core/`, `tests/domains/<name>/`, `tests/mcp/` (both protocol eras over HTTP), `tests/migrate/`, `tests/parity/` (the recorded TS baseline), `tests/support/` (shared harness), `tests/snapshots/tools-list.snapshot.json`.

## Rules

- **Errors.** A service raises `ApiError(Code.<code>, detail)`. REST answers it as RFC 9457 `application/problem+json` with its `code`; an MCP tool answers it as an `Error: <message>` text result. A new error is one `Code` entry plus one `CODES` row in `core/errors.py`; never build an error response by hand.
- **Database.** Every query runs inside `async with run(actor) as tx:` (`core/db.py`): the app pool (`DATABASE_APP_URL`, role `foodable_app`, bound by row level security) for a person or the household token, the owner pool (`DATABASE_URL`) for `SystemActor` work. A nested `run` reuses the transaction; an app run inside a system run raises. Writers that must serialize take `advisory_xact_lock` with the same key strings the TS server used.
- **Time and ids.** Read the time through `core/clock.py` and mint ids through `core/ids.py`, never `datetime.now()` or `uuid4()` directly: the parity replay freezes both.
- **Answer as the TS server did.** The api replaced a TS server and must read and print values as it did. Use `core/js_number.py` (`Number()`, `String(n)`, `Math.round`), `core/js_date.py` (`Date`), `core/js_text.py` (`trim`, UTF-16 length), `core/tz.py` (`Intl` zone names, from the pinned `tzdata`) and `core/zod.py` (`CoerceNumber`, `ZodString`, `ZodUuid` and the rest: zod's coercion and its refusal texts) instead of Python's own; fold sums left (not `sum()`, which compensates) and write regexes with JavaScript's semantics. `docs/agents/mcp-server.md` ("Answering as the TS server did") has the detail.
- **Permissions.** "May this person do that" goes through `can()` in `core/permissions.py`, from the service; the viewer payload's `allowed_actions` is what the web renders by. A guarded MCP tool's action is its `TOOL_ACTIONS` entry; a tool missing from it is refused.
- **The guard.** A destructive tool's service function writes through `run_destructive` (`core/guard.py`): its write names the rows it is about to change on the `SnapshotRecorder` (`capture_by_ids`, `capture_cascade`) and returns a `DestructiveWrite`; the guard checks the household switch, the role and the person's own switch, records an `agent_actions` row and makes it undoable for 24 h. A new guarded tool needs a scenario in `tests/core/test_guard.py`.
- **Flags.** `FLAGS` in `core/flags.py` is the registry (scope `ui` and/or `api`, kind, unit, fallback); the values are the owner's rows in `feature_flag_values` (Settings › Flags), and `FOODABLE_FLAGS` overlays them for a local stack. Gate a tool with `gate="<flag>"` on its `ToolSpec.tool(...)` (absent from `tools/list` and refused by name while off) and a route with `gated_route("<flag>")` (404 while off). The web keeps only names and fallbacks (`apps/web/src/view/lib/flags.ts`).
- **Jobs.** A job is a `Job(name, every, first_after, run)` in its domain's `jobs.py` (or `core/jobs.py`), listed on its `Domain`. Each run takes a session advisory lock per job name, so one replica runs it; `FOODABLE_JOBS=off` runs none (a cutover stage). The log says which replica took each job's lock, and every failed or overlong run.
- **Naming.** snake_case packages and files; tests mirror the path as `tests/<path>/test_<name>.py`; a private module has one leading underscore. Names inside the code follow ruff's `N` rules. `CONTRIBUTING.md` ("Naming") is the full table.

## MCP

`/mcp` is one `FastMCP("Foodable")` built in `core/mcp.py`, stateless, serving both protocol eras. Each domain's `tools.py` registers its tools with `mcp.add_tool(SPEC.tool(Args, handler))`; the spec in its `schemas.py` holds the title, description, annotations, `_meta` and the input and output schemas recorded from the TS server, per token kind. Every tool was ported from the TS server and has goldens in `tests/parity/goldens/`; the recorder is gone and a golden is never edited by hand. Adding, renaming or removing a tool moves pins on the recorded tool list in `tests/mcp/` (`test_snapshot.py`, `test_entry.py`), `tests/parity/` and the web's `tests/parity/`, so ask the owner first, with the question in `docs/agents/mcp-server.md` ("Adding, renaming or removing a tool"), and follow its steps; a changed recorded answer needs the owner's call too. **Before touching `core/mcp*.py`, a `tools.py`, `tests/mcp/` or the FastMCP pin, read `docs/agents/mcp-server.md`.**

## Household data model

The invariants in brief; `docs/agents/data-model.md` has the full rules.

- **One `foods` row is the identity.** Fridge items, grocery lines and recipe ingredients carry a `not null` `food_id`, and "already have" matching (`same_food`) compares `food_id` alone. Names resolve through `normalize_food_name`; `merge_foods` repoints every reference. Supplies are foods with `kind = 'supply'`. Dislikes are free text.
- **Nutrition is per 100 g** (per 100 ml when `nutrition_basis = '100ml'`), and null means unknown, never zero. OFF quality columns follow the same rule (`[]` means OFF listed none) and are written only through `set_food_quality`.
- **Units.** Quantities keep their own unit; `to_grams` (`core/quantity.py`) is the one conversion path. A missing factor is null, never a guessed density.
- **Food-backed meals.** `meal_items` are write-time snapshots; the `meals` totals are their null-aware sum, so every reader of `meals` is unchanged. Free-text meals still work as before.
- **Stock ledger.** Every change to `fridge_items`, manual edits included, writes a `stock_movements` row through `apply_movement` (`domains/kitchen/service.py`), so `ledger_matches_stock` holds. Decrements go oldest expiry first and never below zero.
- **Usuals.** A plain food is a usual when it has live products or `usual_added_at` is set; `usual_product_rows` is the one rule.
- **Step mentions** are warnings computed on read for imported recipes; they never block anything.

## Testing

- `bun run api:test` runs pytest on one worker per CPU, a test file per worker (pytest-xdist, `-n auto --dist loadfile`; about 2.5 minutes); `bun run api:test tests/domains/water` or `-k <name>` narrows it, and a bare `uv run --frozen pytest` in this folder runs serially for debugging. Tests that need Postgres make a throwaway cluster (`tests/support/pg.py`) and need `initdb` on `PATH` or `PG_BIN`; never point a test at a real database.
- `bun run api:test tests/parity/test_parity.py` (about 2 minutes) replays every recorded call in both eras against a seeded database; `-k "water or weight"` runs one domain's.
- `bun run api:lint` is ruff check, ruff format check and pyright strict.
- The `foodable-test` skill says how to start the api on its own or with the web, and which check fits which change.
