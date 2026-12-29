# Self-hosting Foodable

Foodable is a single-household deploy. It is not a public hosted service. A deploy is three processes in front of one Postgres:

- **the api** (`apps/api`, Python): `/api/v1`, `/mcp`, sign-in, OAuth, the background jobs, and the migrations. It is the only process that opens the database.
- **the web** (`apps/web`, Bun): the household pages. It reads and writes everything through the api (`API_URL`).
- **Caddy** (`deploy/Caddyfile`): the one public origin. It sends `/mcp`, `/api/v1/*`, `/auth/*`, `/register`, `/token`, `/authorize`, `/approve`, `/.well-known/*` and `/exports/*` to the api and every other path to the web.

`deploy/compose.yml` runs all of them on one machine ([Docker Compose](#docker-compose)); on Railway they are three services beside a Postgres database ([Railway](#railway)). The images are `deploy/Dockerfile.api`, `deploy/Dockerfile.web` and `deploy/Dockerfile.caddy`, each built from the repo root.

## Running from a checkout

For development, or a machine without Docker. You need Bun 1.4.4 or newer (`bun fmt` needs it; CI pins the version as `bun-version` in `.github/workflows/ci.yml`, and the images as `oven/bun:<version>` in `deploy/Dockerfile.web` and `Dockerfile.api`), [uv](https://docs.astral.sh/uv/) for the api, and Postgres (`initdb` on `PATH`, or `PG_BIN`) for the local database. The old `MrF1ow/nutrition-mcp` URL redirects here.

```bash
git clone https://github.com/MrF1ow/foodable.git
cd foodable
bun install
uv sync --directory apps/api   # the api's Python environment
cp .env.example .env
bun run generate-oauth-creds   # paste into .env
bun run db:dev init            # a local Postgres; paste the DATABASE_URL it prints into .env
bun run db:migrate             # needs DATABASE_URL in .env, and uv
bun run gen:all                # the generated login page and token CSS
bun run widgets:build          # the chat widgets the api serves
```

Then start the api (on :8000) and the web (on http://localhost:8080), each in its own terminal, from the repo root:

```bash
PORT=8000 uv run --frozen --directory apps/api --env-file ../../.env python -m foodable_api.serve
bun run start
```

`uv run` reads no `.env` by itself, so `--env-file` passes the repo's (the path is from `apps/api`), and `PORT=8000` on the command line beats the file's `PORT`. The web reaches the api at `API_URL`, `http://localhost:8000` when unset. `GET /health` on the web, and `GET /healthz` on the api, answer when the process is up; `GET /readyz` answers 200 once the api's database and migrations are ready (the web's asks the api's).

Without Caddy the two processes are two origins, which the household pages handle (the web hands the OAuth paths and export downloads to the api) but an agent's OAuth sign-in does not. To connect an agent locally, run [Docker Compose](#docker-compose), which serves one origin, or call the api's `/mcp` with the household bot token.

## Running more than one instance

The api and the web each may run several replicas, as long as they share one database and the same variables. Authoritative state lives in Postgres.

**Shared in Postgres (every instance sees the same data):**

- Household data (meals, foods, fridge, grocery, recipes, goals, and the rest of the `public` schema)
- Site sessions and OAuth login sessions, including the short-lived approve flow
- Rate-limit windows and authentication bans (`rate_limit_*`)
- Feature-flag values (`feature_flag_values`, the owner's Settings › Flags)
- Recipe fetch memory (host refusals and dead links)
- Recent agent changes (`agent_actions`): what an AI agent deleted, cleared or overwrote, with a snapshot for undo until it is purged
- Export download archives, notices, and every other table the api writes

**Per instance by design (safe to differ between processes):**

- The web's `/app.css` and `/app.js` (the same bytes on every instance of one deployment)
- The api's feature-flag read cache (ten seconds; a switch in Settings › Flags reaches every replica within that)
- The api's `robots.txt` cache for recipe links (a day per host)
- The client-address configuration and the `FOODABLE_FLAGS` overlay, read once at boot
- The api's connection pools and request-scoped transaction context

**Background jobs** run in the api only (export archives, login and site sessions, rate limits, expired recipe drafts, fetch memory, the re-snapshot of today's and planned meals after the fallback backfill (`recipe-fallback-resnapshot`: two minutes after boot, then daily), notifications, the restock runner, the agent-action snapshot purge). Every replica schedules them, and each run takes a Postgres advisory lock per job name, so one replica runs each job at a time; the log says which replica took each job's lock. `FOODABLE_JOBS=off` runs none on that process (the cutover uses it while the old server still runs its own).

## Database

The api talks to Postgres through `DATABASE_URL` and nothing else; the web opens no database. Any Postgres works: Railway, Neon, RDS, a local `initdb` cluster, or the Compose service below. Foodable owns its user accounts (`public.users`), so there is no separate auth service to run.

### Row level security and `DATABASE_APP_URL`

Every transaction tells Postgres who is acting: a signed-in user, the household bot token, or the system. Row level security policies (in `db/migrations/`) use that to keep each household's rows, and each person's own logs, out of anyone else's reach. They bind only the `foodable_app` role, which the migrations create without a password. The api connects with two pools:

- **App pool**, `DATABASE_APP_URL`: everything done for a user or the household token. Point it at the same database as the `foodable_app` role.
- **Owner pool**, `DATABASE_URL`: work the system does (sign-up and sign-in, OAuth, rate limits, the background sweeps), which no household boundary applies to. Migrations always run with `DATABASE_URL`.

To turn it on, set the role's password once as the owner, then set the variable and redeploy:

```bash
psql "$DATABASE_URL" -c "alter role foodable_app password '<a long random password>'"
# DATABASE_APP_URL = DATABASE_URL with foodable_app:<that password> as the user and password
```

When `DATABASE_APP_URL` is unset, both pools use `DATABASE_URL` and the policies are not enforced: that is the state before you set it, and unsetting it is the rollback. The api logs at boot which one it uses (it never prints the URL). A transaction that names no actor fails instead of running as nobody.

### How migrations work

The schema lives only in `db/migrations/`, one SQL file per change, named `<14-digit timestamp>_<verb>_<object>.sql` (verb `create`, `add`, `backfill`, `drop`, `alter` or `rename`; files already on `main` keep their older names). The runner is the api's (`apps/api/foodable_api/migrate/`, `python -m foodable_api.migrate`): Compose runs it as its `migrate` step and Railway as the api's pre-deploy. From a checkout, the root script runs the same runner through uv (`uv sync --directory apps/api` first):

```bash
bun run db:migrate          # apply every pending file
bun run db:migrate --list   # show applied and pending, change nothing
```

The runner does this, in order:

1. It takes a Postgres advisory lock for the whole run, so a second runner (a rolling deploy, a pre-deploy beside a local run) waits, then finds nothing pending.
2. If the `auth` schema is missing, it runs `db/bootstrap.sql` first. The early migrations were written for Supabase and expect the `anon`, `authenticated` and `service_role` roles, a stub `auth.users`, `auth.uid()`, and a `storage` schema. The bootstrap creates only what is missing, so it is a no-op on a database that already has them.
3. It reads the applied versions from `foodable_migrations.schema_migrations`. A database first migrated by the Supabase CLI has that table under `supabase_migrations`; the first real migrate renames the schema in place, so those versions are not applied again. `--list` reads whichever one exists and renames nothing.
4. It refuses to run when a recorded version has no file on disk ("Migration history diverged"). Never delete or rename a migration that has been applied anywhere.
5. It applies each pending file in its own transaction and records the version in the same transaction. A failure rolls that file back, keeps the earlier ones, and stops. A file that contains its own `begin` / `commit` is rejected before anything runs.

Do not skip migrations, and do not change the schema by hand: schema changes ship only in those files.

### Upgrading an existing deploy

Update to a [release](https://github.com/MrF1ow/foodable/releases) rather than whatever is on `main`. Releases are cut at points where every migration and the code that needs it have both landed. Read the notes first: the **Breaking changes** and **Contract migrations** sections list what can affect your data. From a fork:

```bash
git fetch upstream --tags
git merge <tag>   # the release you are updating to
```

Moving from the single Bun server to the three services needs a release that has `deploy/railway/railway.ts` (`git cat-file -e <tag>:deploy/railway/railway.ts` succeeds). The first one is the next release cut after the split; until it exists, merge `upstream/main` instead of a tag.

A deploy that still runs the single Bun server (one service from the old root `Dockerfile`) moves to the three services once: create caddy, api and web beside it (see [Railway](#railway)), set their variables from the old service's, deploy them, then move the domain to caddy and stop the old service. A deploy that already runs the three services deploys the merged checkout by hand, as `deploy/railway/cutover.md` gives (`railway up` per service, the api first); nothing deploys on a push.

1. Back up. Take a host snapshot or `pg_dump`, and run `export_all_data` for each member as a second copy.
2. Dry-run the pending migrations against a copy of your data, locally:

    ```bash
    pg_dump "$DATABASE_URL" --data-only --schema=public -f prod-data.sql
    bun run db:dryrun --data prod-data.sql --pending-from <version>
    ```

    `<version>` is the first migration your database has not applied (`bun run db:migrate --list` shows it). This uses a throwaway local Postgres and never touches the remote database. Set `PG_BIN` if `initdb` is not on your `PATH`.

3. Apply migrations, then run the matching code. The new code expects the new schema, so do not run it first. On Railway the api's pre-deploy command does this for you (see [Railway](#railway)).

### Rehearsing migrations on a production copy

There is no staging deploy yet, so every pull request that adds a migration is rehearsed on a copy of production's data before it merges. On Railway, where Postgres is internal-only, one command does it:

```bash
bun run db:rehearse            # needs the Railway CLI, logged in, and an ssh key Railway knows
bun run db:rehearse --list     # only print what production has not applied
printf '%s' "$URL" | bun run db:rehearse --from-url -
```

It reads production's applied versions from `foodable_migrations.schema_migrations` and compares them with `db/migrations/`. When nothing is pending it says so and stops. Otherwise it streams a data-only `pg_dump` of the `public` schema from the `Postgres` service container (`railway ssh`; both calls only read) into a fresh private directory outside the repo (mode 700, dump 600) and runs `db:dryrun --data <dump> --pending-from <first pending>`, which applies the pending files with the api's runner. The throwaway cluster lives in the same directory, and the directory is deleted when the run ends, on success, failure or Ctrl-C.

Flags: `--key <path>` is the ssh identity (default `~/.ssh/id_github_personal`); `--project`, `--service` and `--environment` name a different deploy (defaults: this deploy's project, `Postgres`, `production`). `--from-url` runs the same two reads with the local `psql` and `pg_dump` on the database a URL names (a tunnel, a restored copy, another host); pass `-` and the URL on stdin, because `bun run` echoes its arguments. There is no `--pending-from`: the dump carries production's current schema, so it only loads into a baseline that stops exactly where production does. It fails, without dumping, when the checkout is behind production (rebase) or when a new migration sorts before one production already has (renumber it).

The dump is the household's real data. Never copy it elsewhere, and never paste rows or failing statements' values into a pull request or an issue: the repository is public. Report counts and pass or fail only. The `foods` circular foreign key warning from `pg_dump` is harmless here.

### Checking that no data changed

`db:check-data` prints, for every household table, its row count and an md5 over its rows, as JSON in a fixed order. Two runs on the same data print the same bytes, so `diff` is the check: take one before a cutover, a restore or a rehearsal and one after, with nobody writing in between.

```bash
printf '%s' "$DATABASE_URL" | bun run db:check-data --url - > before.json
# … the change …
printf '%s' "$DATABASE_URL" | bun run db:check-data --url - > after.json
diff before.json after.json    # empty: the household's data is the same
```

Pass the URL on stdin (`--url -`): `bun run` echoes its arguments. Use the owner URL (`DATABASE_URL`): the script refuses a role that row level security binds, which would see every table empty. It only reads, in one read-only transaction, and it never reads the repo's `.env`. Sessions, tokens, caches and other operational tables are left out; `scripts/db-check-data.ts` lists both sets.

### Local Postgres (no Docker)

For day-to-day development, use a persistent local cluster:

```bash
bun run db:dev init          # creates ~/.local/share/foodable/pg, migrates, prints DATABASE_URL
# paste DATABASE_URL into .env (default port 54330, database foodable)
```

Override paths with `FOODABLE_PG_DIR` and `FOODABLE_PG_PORT` (default **54330**, clear of the Supabase CLI's **54321–54324** in case an old local stack is still around; the migration dry run picks a free port unless you set `PG_DRYRUN_PORT`). Logs live in `postgres.log` inside the data directory. Other commands: `start`, `stop`, `status`, `url`, `migrate`. Set `PG_BIN` when `initdb` is not on your `PATH`.

### Moving data between databases

`db:import-postgres` copies the `public` data of one migrated Postgres into another. Use it to move hosts, or to pull a copy of production into local development:

1. Bring both databases to the same migration version (`bun run db:migrate` against each).
2. Initialize the target if it is local (`bun run db:dev init`).
3. Copy:

    ```bash
    bun run db:import-postgres --from "$OLD_DATABASE_URL" [--to "$NEW_DATABASE_URL"]
    bun run db:import-postgres --from "$OLD_DATABASE_URL" --check-only   # preconditions only
    ```

`--to` defaults to the `db:dev` database. The importer refuses when the two URLs name the same database, when the migration histories differ (it reads `foodable_migrations`, or `supabase_migrations` on a source that has not been migrated since the rename), or when the target already has rows. The source is only read. It reports row counts per table and checks that every password hash came across. The same steps move a database off an old Supabase project: its session pooler URL is just another `--from`.

**systemd user unit** to start the local Postgres at login (adjust paths):

```ini
[Unit]
Description=Foodable dev Postgres
After=network.target

[Service]
# db:dev start returns once Postgres is up; a oneshot unit that remains
# "active" keeps the server running in its cgroup until ExecStop.
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=/path/to/foodable
# systemd's user PATH often lacks a version manager's Postgres (mise, asdf):
# point PG_BIN at the directory that holds initdb and pg_ctl.
Environment=PG_BIN=/path/to/postgres/bin
ExecStart=/usr/bin/bun run db:dev start
ExecStop=/usr/bin/bun run db:dev stop

[Install]
WantedBy=default.target
```

### Merging duplicate foods

`bun run foods:merge-duplicates` merges foods that are certainly the same: same household, same kind, both live, not a product, the same name once case and punctuation are ignored ("All purpose flour" and "all-purpose flour"), and the same brand (or both none). A group of three spellings becomes one food.

- **Which row is kept:** the one with the most references (fridge items, grocery lines, recipe ingredients, meal items, stock movements), then the oldest, then the lower id. Everything moves to it, and the dropped name becomes another name for it.
- **What is filled:** a field known on one row only (nutrition, grams per each, grams per ml, default unit) is copied to the kept row. Allergens are combined. A dropped row that reads its numbers from Open Food Facts brings that reading along when the kept row has no numbers of its own, so the kept row reads what the dropped one did.
- **What is skipped and listed:** pairs that disagree. A unit factor or default unit set differently on both rows (a blank unit counts as grams). Nutrition on both rows that is not identical, field for field, including which fields are unknown. Both rows having products, or both having a usual product. A dropped name that is already another food's name.
- **Never merged:** plurals ("egg" / "eggs"), synonyms, word-order variants, different brands or kinds, products and archived rows.

It is not a migration and does not run on deploy. Run the dry run first: it prints each kept row and why, each dropped row, the fields that will be filled and every skipped pair with its reason, and writes nothing. Review it, then apply:

```bash
bun run foods:merge-duplicates          # dry run (default)
bun run foods:merge-duplicates --apply  # merge exactly what the dry run listed
```

They run the api's `python -m foodable_api.cli merge-duplicate-foods` through uv, on the `DATABASE_URL` in `.env` or the shell; on Railway run that module in the api service (see [Railway](#railway)). `--json` prints the report as JSON. Each merge is its own transaction; a failed merge is reported and the rest continue, and a second `--apply` finds nothing to do. Reverting the code does not undo merges already applied.

After each merge it commits, `--apply` also chooses the kept food's numbers again and updates the meals from today on that hold either food, or a recipe that uses it. A failure in that step is printed on stderr with its cause, while the merge stays merged: it is counted as merged and the exit code stays 0. A second `--apply` finds nothing left to merge, so it does not run that step again.

**Foods and their ingredients.** `python -m foodable_api.cli concepts-report` prints what matching foods to their ingredients (the Open Food Facts taxonomy) does to your catalog, for you to read before the foods that share an ingredient are merged by themselves. It takes no arguments and writes nothing: it runs in one transaction that Postgres holds read-only. For each household it prints a section per count, each with up to 50 examples: the names that give one ingredient, several or none, the pairs of foods that would merge (with both foods' calories and whose numbers win), the pairs that would be skipped and why (a food someone kept separate is listed here too, beside the food it would have joined), and the fallback each plain food has (foods with numbers of their own need none and have a section of their own). The foods without numbers are all listed by name, since each is filled in from that list. On Railway: `railway ssh -s api -- python -m foodable_api.cli concepts-report`. It exits 1 with one `concepts-report: <reason>` line when the database cannot be reached, the ingredient list is empty, foods have not been matched to ingredients yet, or a full import of the Open Food Facts copy is still running; a read the database refuses names its sqlstate, and nothing else is printed (no connection string, no stack trace).

### Finding slow queries

Production Postgres keeps two records of query time: the `pg_stat_statements` extension (totals per query shape) and the server log, which records every statement slower than 200 ms. Start performance work from these, not from guesses.

Enable them once per database. `pg_stat_statements` must be in `shared_preload_libraries` (Railway's Postgres image already lists it; elsewhere add it and restart Postgres). The slow log needs only a reload:

```sql
create extension if not exists pg_stat_statements;
alter system set log_min_duration_statement = '200ms';
-- Never write bound values to the log: they include login tokens.
alter system set log_parameter_max_length = 0;
alter system set log_parameter_max_length_on_error = 0;
select pg_reload_conf();
```

On Railway the database is internal-only, so run psql inside the Postgres service container (`<project-id>` is your Railway project):

```bash
# the ten query shapes with the most total time
railway ssh -p <project-id> -s Postgres -e production -- \
  'psql "$DATABASE_URL" -c "select calls, round(total_exec_time) as total_ms, round(mean_exec_time::numeric, 1) as mean_ms, left(query, 120) as query from pg_stat_statements order by total_exec_time desc limit 10"'

# confirm the slow log is on
railway ssh -p <project-id> -s Postgres -e production -- \
  'psql "$DATABASE_URL" -c "show log_min_duration_statement"'
```

Slow statements appear in the Postgres service's logs as `duration: … ms  statement: …` (Railway dashboard, or `railway logs -s Postgres`). `select pg_stat_statements_reset()` starts the totals over, for example after a fix ships.

## Environment variables

Each service reads only its own; `.env.example` describes every name, and `deploy/compose.yml` shows which service gets which. Locally the api and the web both read the repo's `.env` (the api through `uv run --env-file`).

**The api** (`apps/api/foodable_api/core/config.py` reads them once at boot and stops with the variable's name, never its value, when one is wrong):

| Variable                   | Required                      | Purpose                                                                                                                                                   |
| -------------------------- | ----------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `DATABASE_URL`             | yes                           | Postgres connection string (the owner role; migrations always use it)                                                                                     |
| `DATABASE_APP_URL`         | recommended                   | The database as `foodable_app`, so row level security applies (see [Database](#database))                                                                 |
| `OAUTH_CLIENT_ID`          | no                            | A pre-registered MCP OAuth client's id (`bun run generate-oauth-creds`). Unset, only clients that register themselves (`POST /register`) connect          |
| `OAUTH_CLIENT_SECRET`      | this or `SESSION_SECRET`      | That client's secret. With neither this nor `SESSION_SECRET` set the api does not start                                                                   |
| `SESSION_SECRET`           | this or `OAUTH_CLIENT_SECRET` | Signs export download links (min 32 chars; `generate-oauth-creds`); unset, `OAUTH_CLIENT_SECRET` is used. A new value voids the links already handed out. |
| `OFF_USER_AGENT`           | for the copy                  | Open Food Facts User-Agent, `Foodable (you@example.com)`. The production api sends it on every download                                                   |
| `OFF_REGION`               | no                            | Which export the copy keeps: `us` (default), `europe` or `all`. Unset or blank means `us`. Anything else stops the api from starting                      |
| `PUBLIC_ORIGIN`            | production                    | Canonical public origin, `https://foodable.example.com`                                                                                                   |
| `APP_ENV`                  | set by the image              | `production` in a deploy (the images set it), else `local` (default) or `test`. Production turns the dev-only routes and test seams off.                  |
| `CLIENT_IP_SOURCE`         | production                    | Where the visitor's address comes from: `socket`, `x-real-ip` (behind Caddy) or `x-forwarded-for` (see [Client address](#client-address-rate-limits))     |
| `TRUSTED_PROXY_HOPS`       | no                            | With `x-forwarded-for`: which hop from the right is the visitor (default 1)                                                                               |
| `TRUSTED_PROXY_CIDRS`      | no                            | Peers (the web, Caddy) whose `X-Foodable-Client-IP` names the visitor: CIDR ranges, comma separated, or `none`. Unset: the private ranges.                |
| `CLOUDFLARE_ORIGIN_SECRET` | when Cloudflare fronts it     | The secret Cloudflare's transform rule sends (32+ characters)                                                                                             |
| `ALLOWED_ORIGINS`          | no                            | Extra CORS origins, comma separated. Localhost is already allowed.                                                                                        |
| `ALLOWED_REDIRECT_URIS`    | no                            | Extra OAuth redirect URIs (comma separated), exact match after URL normalization                                                                          |
| `FOODABLE_SIGNUP_POLICY`   | no                            | `closed` (default), `invite` or `open` (see [First-user flow](#first-user-flow))                                                                          |
| `FOODABLE_FLAGS`           | no                            | Flag overrides over the owner's switches (see [Feature flags](#feature-flags))                                                                            |
| `FOODABLE_JOBS`            | no                            | `on` (default) or `off`: whether this process runs the background jobs                                                                                    |
| `PORT`                     | no                            | Listen port, default `8080`                                                                                                                               |

**The web** reads `API_URL` (where it reaches the api; default `http://localhost:8000`, compose `http://api:8080`), `PUBLIC_ORIGIN`, `APP_ENV`, `CLIENT_IP_SOURCE` (required in production, as on the api), `TRUSTED_PROXY_HOPS`, `CLOUDFLARE_ORIGIN_SECRET`, `ALLOWED_ORIGINS` and `PORT`. It gets no database URL and no session or OAuth secret.

**Caddy** reads `API_UPSTREAM` and `WEB_UPSTREAM` (host:port of the api and the web), `PORT`, and `TRUSTED_PROXIES`: the ranges of the proxy in front of it whose `X-Real-IP` or `X-Forwarded-For` Caddy believes, **space separated** (for example `private_ranges` or `10.0.0.0/8 fd00::/8`, never commas). Unset, it trusts nobody and the visitor is the connecting address.

`PUBLIC_ORIGIN` is how a deploy stays host-agnostic. When it is set on the api, the origin it advertises (OAuth metadata at `/.well-known/oauth-authorization-server`, the `/authorize` URLs inside it, the 401 `resource_metadata` challenge, the MCP icons) is that origin, and `X-Forwarded-Host` / `X-Forwarded-Proto` are ignored, so a client that sends a different forwarded host cannot steer them. Leave it unset on a laptop: then the request `Host` and `X-Forwarded-*` win, which is what local development needs.

## The Open Food Facts copy

Barcode and name lookups read a local copy of Open Food Facts in the same Postgres. They do not call Open Food Facts. The production api (`APP_ENV=production`, jobs on) downloads the export for `OFF_REGION` and then the deltas. A local stack and the tests stay empty unless a parity run loads fixtures from `FOODABLE_PARITY_OFF_DIR`.

### Disk space

The `us` copy is the default and the one to plan for. Measured on a live deploy on 2026-12-19, five days after its first import:

| What                                  | Size                                     |
| ------------------------------------- | ---------------------------------------- |
| Products kept                         | 1.02 M                                   |
| `off_products` table                  | 1,357 MB                                 |
| Its indexes                           | 164 MB                                   |
| Its TOAST (long product JSON)         | 121 MB                                   |
| **The copy in all**                   | **1,642 MB (about 1.7 GB)**              |
| The whole database, household data in | 1,660 MB                                 |
| The Postgres volume (`df`)            | 1.9 GB used of 4.6 GB (Railway's "5 GB") |

So the copy is nearly all of the database: one household's own data is tens of MB. The rest of the volume is Postgres's own files and WAL. Have **3 GB free before the first import**; afterwards about 2.7 GB stays free on a 5 GB volume.

The download is streamed and never stored: every region reads the whole 14 GB dump, but only the kept products reach the disk. The first import took 28 minutes. The weekly full run and the 6-hourly deltas rewrite only products that changed, so the copy grows slowly after that. The `off-sync: full import … size=<bytes>` log line gives the copy's current size.

Each product now also keeps its Open Food Facts categories and, when its ingredients are one known thing, a `concept` (for example `en:rolled-oats`). That makes the JSON kept for a product 2.1% larger. A full `us` import measured on 2026-12-22 on an Apple laptop kept 1,016,943 products, 26,501 of them (2.6%) with a concept, and wrote a copy of 1,707,884,544 bytes (the table, its TOAST and its indexes, the same total as above). It took 1,061 s (17.7 minutes) and peaked at 501 MiB of memory. A small `off_concepts` table (6,901 rows on that run) holds Open Food Facts' ingredients taxonomy. The first import after this release logs the new `size=`.

The other regions are rough estimates at about 1.65 KB a product: `europe` (2.5 to 3.5 M products) about 4 to 6 GB and `all` (4.85 M) about 8 GB, so `all` does not fit a 5 GB volume and `europe` may not. Check the free space before you change the region. Change the region in one deploy. The next run replaces the copy. Clear `ready` or empty `off_products` only when the log shows no `off-sync` run in progress.

A run stops itself after 6 hours and starts over from the beginning at its next try: there is no checkpoint. An `all` import that takes longer than 6 hours therefore never finishes, and restarts every time. If the log shows `failed …: timed out after 6 h` for a region, set `OFF_REGION` back to a smaller one.

### The extra full import after this release

The copy records which version of its kept fields wrote it (`off_sync_state.kept_version`, against `KEPT_VERSION` in `core/off_sync.py`). The release that adds categories and concepts raises that version, so **the first hourly check after it deploys runs one extra full import**, at any hour, as a region change does. It reads the whole 14 GB dump again, about as long as the first import (28 minutes on the first deploy, 17.7 minutes on the laptop above), and writes every product in it, not only the ones Open Food Facts changed, so the products OFF has not touched since get their categories and concept too. Plan for that:

- It rewrites every row, so Postgres holds the old and new version of each, in the table, its TOAST and its indexes, until autovacuum reuses the old ones: **free space about the size of the whole copy** (about 1.7 GB for `us`: the heap, TOAST and indexes of the table above) plus the WAL it writes meanwhile. The files do not shrink afterwards, they are reused. **A host without that room** (an `europe` copy on a small volume) must not let the volume fill, since Postgres then refuses the household's own writes too. Grow the volume first, or start the new api with `FOODABLE_JOBS=off`, run `update public.off_sync_state set ready = false; truncate public.off_products;` in psql, and start it again with the jobs on: the import then fills an empty table, and barcode and name lookups fail until it ends.
- Barcode and name lookups keep answering from the rows already there, and a row not yet rewritten has no categories or concept until the import ends.
- It downloads the taxonomy first (about 4 MB). If that cannot be loaded, the import stops before it writes a product. The log shows `off-sync: concepts failed: …` and then `off-sync: failed download: concepts: …`, or `off-sync: failed write: …` when the database refused the taxonomy.
- `kept_version` moves only when the import has finished, so an extra import that stops (the taxonomy, a dump that fails or ends short, a database error, the 6 hour limit) starts again at its next try, 6 hours later (longer when OFF asked with `Retry-After`). The rows it did write stay and read fine. Meanwhile a copy that is filled and in the right region keeps taking its delta files, whatever stopped the extra import (except the 6 hour limit, when that run has no time left, and an answer with `Retry-After`, when nothing more is asked of OFF until that wait is over). The products the deltas write take their concept from the taxonomy already stored, and the wait holds. A product a delta file had already brought past the dump keeps its newer version, whether the extra import ends or stops (next point), so the files that run while it waits follow foods like any others (see "Keeping foods in step with the copy"). What waits: the weekly full import, which the extra import replaces until it has run, and a first install or a region change while the extra import is owed, which take no delta files, so a new copy does not fill until the extra import works.
- The copy never goes back. The extra import writes every row, but a product the copy holds at a later version than the dump (a delta file took it past the dump, or the dump is older than the files) keeps its own values and its version: from the dump it takes only its categories and its concept, each when it has none (a row the older release wrote). A product at the same or an older version is replaced whole. So a food is compared with a product that is not older than before the import, and the follow step runs after the extra import as after any other full import.
- A weekly full import after that writes only changed products, and a product Open Food Facts has not changed keeps the concept it got in the rewrite. A weekly import whose taxonomy download fails goes on with the taxonomy already stored.
- After you have rolled back to an image from before this release and then gone forward again, set `kept_version` back to 0 in psql (on Railway, inside the Postgres service container as above): `update public.off_sync_state set kept_version = 0 where id = 1;`. The older image writes products without categories and leaves their old concept, and nothing else tells the copy. The next hourly check then runs the extra full import once more. A rollback between two later releases with the same `KEPT_VERSION` does not need it.

The copy's state shows only in the api log (logger `foodable.off_sync`). An hourly check with nothing due logs nothing. The lines:

| Line                                                                                                                                                                 | When                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| -------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `off-sync: full import region=<r> kept=<n> deleted=<n> unknown_schema=<n> size=<bytes> took=<s> followed=<n> copied=<n> skipped=<n> rewrite=<bool> with_concept=<n>` | A full import finished. `kept` is the region's products in the dump, `size` the table's size on disk, `followed` the foods the follow step changed, `copied` the values it copied onto them, `skipped` the values it held back because Open Food Facts had none usable (all 0 while `off-follow` is off, see below), `rewrite` whether it wrote every row (see above), `with_concept` the products that have a concept               |
| `off-sync: concepts loaded=<n>`                                                                                                                                      | A full import replaced `off_concepts` with Open Food Facts' ingredients taxonomy (about 6,900 entries)                                                                                                                                                                                                                                                                                                                               |
| `off-sync: concepts failed: <error>`                                                                                                                                 | The taxonomy could not be loaded: the download failed, was not a JSON object, was over 16 MiB or had fewer than 1,000 usable entries, or the database refused it. The stored taxonomy stays. A weekly import goes on with it and logs nothing more. An extra full import stops before it writes a product, and only then `off-sync: failed <stage>: …` follows (stage `download`, or `write` when the database refused the taxonomy) |
| `off-sync: deltas files=<n> upserted=<n> deleted=<n> unknown_schema=<n> followed=<n> copied=<n> skipped=<n>`                                                         | A delta check finished (`files=0` when nothing was new). `followed`, `copied` and `skipped` are the same counts, added up over its files                                                                                                                                                                                                                                                                                             |
| `off-sync: <found> of <total> household barcodes in the copy; missing: <codes>`                                                                                      | After the first full import, and after a region change                                                                                                                                                                                                                                                                                                                                                                               |
| `off-sync: failed <stage>: <error>`                                                                                                                                  | A run stopped (stage `index`, `download`, `parse`, `write` or `delete`). The next try waits 6 hours, or longer when OFF asked with `Retry-After`. After a failed extra full import a filled copy usually still takes its delta files (see above)                                                                                                                                                                                     |
| `off-sync: delete skipped: saw <n> of <row_count>`                                                                                                                   | The dump held fewer than 80% of the copy's rows, so nothing was deleted                                                                                                                                                                                                                                                                                                                                                              |
| `off-sync: skipped <n> unreadable lines`                                                                                                                             | Lines of a dump or delta file that were not usable JSON products                                                                                                                                                                                                                                                                                                                                                                     |
| `off-sync: jobs are off, so the Open Food Facts copy will not fill`                                                                                                  | At boot, on a production api with `FOODABLE_JOBS=off`                                                                                                                                                                                                                                                                                                                                                                                |

### Keeping foods in step with the copy

The `off-follow` flag makes the foods that came from Open Food Facts follow it. It is off by default, and the owner sets it per household in **Settings › Flags**. While it is on, a food whose nutrition source is still Open Food Facts and whose barcode is in the copy takes the product's changes: the numbers (calories, protein, carbs, fat, fiber, sugar, alcohol) and the quality tags. A food whose numbers a person changed is `manual` and is left alone. It runs after each delta file that is read, in one step with that file's cursor update, and after every full import: the weekly one, the extra one, a region change's and a stale cursor's. An hourly check with no new delta file runs none. The copy never goes back (see above), so a food is never compared with an older product than the copy held before. If a file in the middle of a check fails, the files before it are kept with their follow and cursor; a file that keeps failing holds the foods back as it holds the copy back, and the weekly full import still follows. The `off-sync:` log lines above count what it did.

Before you switch it on:

- The first pass after it is on copies Open Food Facts' current numbers onto every food still marked as from Open Food Facts, wherever they differ from the food's own, and the quality tags the same way. There is no undo for those writes, and switching the flag off puts nothing back: it only stops later passes.
- A food merged before this release with the other food's numbers picked may still be marked as from Open Food Facts, so its picked numbers would be replaced. Look through your merged foods first. Changing one of a food's numbers makes it `manual`.

## Feature flags

The flags are listed in `FLAGS` in `apps/api/foodable_api/core/flags.py`, each with its fallback: a temporary flag is off and a kill switch is on until the owner switches it. The owner switches them for the household in **Settings › Flags**; the values are rows in `feature_flag_values`, and every api replica sees a switch within ten seconds. The api evaluates every flag; the web only renders by the ones the api hands it.

`FOODABLE_FLAGS`, read by the api at boot, overlays the owner's switches for a local stack or a self-hosted box: comma-separated `name:mode` pairs, for example `mcp-share-links:internal` or `mcp-share-links:all`. A listed flag takes its mode over the owner's value and the fallback; a flag it does not list keeps the owner's value. Modes:

- `all`: on for every request.
- `off`: off for every request (this is how you disable a kill switch locally).
- `internal`: on for the deploy's owner accounts: for a per-user flag, only when the signed-in member's role is `owner`; for a per-household flag, whenever the request has a household (household token, background jobs, or a member's household).

Unknown flag names and unknown modes log a warning once at startup and are ignored.

**Retiring a flag:** remove it from `FLAGS` (and the web's names and fallbacks in `apps/web/src/view/lib/flags.ts`) in one pull request, and drop it from `FOODABLE_FLAGS` if you set it there.

Share links make public pages that need no sign-in (`/s/:token`). They stay off, with no Share buttons and every link answering 404, unless `mcp-share-links` is on; no other flag turns them on.

## Members and agents

Each member can set their own picture under Settings › Account (Change photo, Remove photo) and it shows wherever the app shows their initials; nobody can set another member's. The browser crops the chosen photo to a square and shrinks it to 256 by 256 before uploading, and the api accepts only a JPEG, PNG or WebP of at most 64 KB that is square and no larger than 256 pixels, judged by the file's own bytes. Pictures live in Postgres (`member_avatars`), are served to signed-in members of the same household at `/avatars/<user id>` with `nosniff` and a policy that never renders them as a page, and are removed with the member. They are not part of the data export.

The grocery, store and kitchen admin tools for AI agents (`list_stores`, `create_store`, `update_store`, `delete_store`, `reorder_stores`, `set_store_sections`, `clear_grocery_list`, `move_grocery_lines`, `update_grocery_line`, `delete_grocery_lines`, `move_fridge_items`, `delete_fridge_items`, `remove_usual`) are always listed; the ones that change or remove data go through the guard described below.

## Agent changes and undo

Destructive MCP tools (the delete, clear, remove, discard and merge tools, `set_nutrition_goals` when it clears a goal target, name or note, and the admin tools above that change or remove data; not `list_stores`, `create_store` or `delete_account`) change data without asking the agent's user first. Foodable records each one and lets the household undo it:

- **Settings › AI connections** has a "Your agents can delete" switch for each person: it covers the agents that person connected, and it is off until they turn it on. An agent never deletes more than its person can in the app, so a member's agent cannot change stores however their switch is set. Under it the household owner has "Any agent can delete" (shown to the owner only): when it is Off, no member's agents delete, whatever their own switch says, and a member sees their own switch drawn Off and disabled (nothing to press), with "Turned off for the household by" and the owner's name under it as its reason. When either switch refuses, agents can still read and add, but a destructive tool returns a message naming that switch, and nothing changes. The household switch is stored in the household preferences, so it works the same with or without feature flags. Each person's switch is a column on their household membership. When the per-person switch was added, every member started with the household switch's value at that moment, so no agent gained a right it did not have; a member added after that starts Off. The household token acts as the owner, so it follows the owner's own switch and role. An agent deletes only the entries of the person it acts for, like in the app: a delete or clear that names another member (`target_member`) is refused with nothing changed, even when both people's switches are On. An agent also adds and changes only its own person's entries and settings (timezone, weight unit, widgets, alcohol tracking): `target_member`, another member's `user_id` on the household token, another member's `member_id` in `log_meal` or `log_recipe_portion`, and another member's portion in `eat_fridge_item` are refused the same way, so the household token writes only the owner's entries there, while reading another member's entries is unchanged. Recipes are the exception: a recipe log (`log_recipe_for_people`, and `cook_recipe` for the members in `portions_by_member`) may write a meal into any household member's log, whatever the role, and each person can delete what they didn't eat; and the owner's agent (their own login or the household token) may set any member's portions and own version of a recipe (`set_recipe_portion`, `set_recipe_variant`, `clear_recipe_variant`); a member's or admin's agent sets only their own.
- **Recent changes**, on the same page, lists what agents changed (a sentence saying what, then the connection and when). Each row has a ⋯: Undo, which the owner, or the member the agent acted as, can use within 24 hours, or a line saying why there is none (undone, no longer undoable, or who can undo it). A connected app's ⋯ has Changes, which narrows the list to that app's changes (`?app=`) with a Show all to bring every change back. An undo restores only what the action changed; if a person has edited the same data since, it can stop with a conflict and change nothing.
- Each entry keeps a snapshot of the rows it changed for those 24 hours, then the api's `agent-action-purge` job (every 15 minutes, one replica at a time) clears the snapshot. The entry stays as history. The snapshot is the only place deleted contents survive, so a database backup taken inside the window contains them.
- Migration `20261114000000_agent_actions.sql` adds the `agent_actions` table; it is additive.

## Client address (rate limits)

Sign-in, OAuth and failed `/mcp` auth share per-address buckets, and the access logs record the address. The api and the web each work out the visitor from `CLIENT_IP_SOURCE`, `TRUSTED_PROXY_HOPS` and `CLOUDFLARE_ORIGIN_SECRET`, read once at boot (see `.env.example`). Nothing infers them from the platform, and with `APP_ENV=production` (every image) both refuse to boot while `CLIENT_IP_SOURCE` is unset.

**Behind Caddy** (Compose, or Railway's caddy service): `CLIENT_IP_SOURCE=x-real-ip` on the api and the web. Caddy overwrites `X-Real-IP` with the visitor it worked out, and only Caddy reaches the two services. Caddy believes the proxy in front of it only when that proxy's address is in `TRUSTED_PROXIES`; on Railway, start with `private_ranges` and check it against the address Caddy logs (`deploy/railway/cutover.md` does this). When the web calls the api for a page, it passes the visitor in `X-Foodable-Client-IP`, which the api believes only from a peer inside `TRUSTED_PROXY_CIDRS` (default the private ranges); Caddy strips that header from every request it forwards to the api.

**Cloudflare in front** — the connecting address is a Cloudflare egress address, and Cloudflare forwards `CF-Connecting-IP`, but any caller can reach the origin from a Cloudflare IP with a forged `CF-Connecting-IP`. To trust the visitor address, generate a shared secret (`openssl rand -hex 32`), set `CLOUDFLARE_ORIGIN_SECRET` on the api and the web, and in the Cloudflare dashboard add a **Request Header Transform Rule** for your hostname: Rules → Transform Rules → Modify Request Header → set header `x-foodable-origin-secret` to that value. A service honours `CF-Connecting-IP` only when that header matches (constant-time compare), the address it resolved is in a Cloudflare range, and the secret is configured. Without the rule, rate limits key on the Cloudflare edge address: safe but coarse. **Authenticated Origin Pulls** does not work on Railway because TLS terminates at Railway's edge; the header secret is the supported mechanism.

**No proxy at all** (a process that faces visitors directly): `CLIENT_IP_SOURCE=socket`, the default outside production.

**nginx in front of Caddy** — `$proxy_add_x_forwarded_for` **appends** the client address. Either add `proxy_set_header X-Real-IP $remote_addr;` (Caddy reads `X-Real-IP` first) and put nginx's address in Caddy's `TRUSTED_PROXIES`, or point nginx at the api and the web yourself and use `CLIENT_IP_SOURCE=x-forwarded-for` with `TRUSTED_PROXY_HOPS=1`. With `x-forwarded-for`, **too many** `TRUSTED_PROXY_HOPS` walks left into client-supplied entries and lets them choose their rate-limit key; **too few** keys everyone behind the proxy on one address (coarse but not spoofable). A header your proxy does not overwrite has the same spoofing effect as too many hops.

## Reverse proxy

`deploy/Caddyfile` is the deploy's front door, built into `deploy/Dockerfile.caddy` (which validates it at build). It routes `/mcp`, `/api/v1/*`, `/auth/*`, `/register`, `/token`, `/authorize`, `/approve`, `/.well-known/*` and `/exports/*` to `API_UPSTREAM` and everything else to `WEB_UPSTREAM`, sets `X-Real-IP`, streams `/mcp` unbuffered and compresses everything else. It serves plain HTTP on `PORT`: terminate TLS in front of it (Railway's edge, Cloudflare, or your own proxy), set `PUBLIC_ORIGIN` on the api and the web to the origin clients actually type, and pass `X-Forwarded-Proto` so cookies get the Secure flag. nginx in front of Caddy:

```nginx
server {
    listen 443 ssl;
    server_name foodable.example.com;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
```

With `PUBLIC_ORIGIN=https://foodable.example.com` the advertised OAuth `/authorize` base URL stays that origin even if a request forges `X-Forwarded-Host`. The api's image runs `python -m foodable_api.serve` and the web's `bun --smol src/index.ts`, both on port 8080.

## Docker Compose

`deploy/compose.yml` runs the whole deploy on one machine: Postgres 17, a one-shot `migrate` step (`python -m foodable_api.migrate`, from the api image), the api, the web and Caddy, on one origin at `FOODABLE_PORT` (default 8080).

```bash
docker compose -f deploy/compose.yml up -d            # the released images from GHCR
docker compose -f deploy/compose.yml up -d --build    # or build from this checkout
```

Each release publishes `ghcr.io/mrf1ow/foodable-api`, `-web` and `-caddy` for amd64 and arm64 (`.github/workflows/publish-images.yml`). `FOODABLE_VERSION` picks the tag:

| `FOODABLE_VERSION`      | Moves to      | Use it for                                                               |
| ----------------------- | ------------- | ------------------------------------------------------------------------ |
| `0.2.0` (exact)         | never         | full control; you bump it                                                |
| `0.2` (release line)    | each `0.2.x`  | patches only (recommended while the major is 0, where a minor can break) |
| `1` (major, from 1.0.0) | each `1.x.y`  | features and fixes without breaking changes                              |
| `latest` (default)      | every release | following everything                                                     |

A rebuilt older release moves only its exact tag.

Compose reads its variables from the shell or from `deploy/.env` beside the file, never the repo's `.env`. Set `DATABASE_PASSWORD` (letters and digits only: it goes into a URL), `OAUTH_CLIENT_ID`, `OAUTH_CLIENT_SECRET`, `SESSION_SECRET` and `OFF_USER_AGENT`; the file refuses to start without them. `OFF_REGION` defaults to `us`. `PUBLIC_ORIGIN`, `ALLOWED_ORIGINS`, `ALLOWED_REDIRECT_URIS`, `FOODABLE_SIGNUP_POLICY`, `FOODABLE_FLAGS`, `CLOUDFLARE_ORIGIN_SECRET` and Caddy's `TRUSTED_PROXIES` are optional. The api and the web start only after `migrate` succeeds, and each service gets only the variables it reads.

### Updating

```bash
docker compose -f deploy/compose.yml pull
docker compose -f deploy/compose.yml up -d
```

`up -d` reruns `migrate` with the new api image, and the new api and web start only once it succeeds; if it fails, the old containers keep running. Take a database backup first (`docker compose -f deploy/compose.yml exec postgres pg_dump -U postgres foodable > backup.sql`): migrations only move forward.

To update automatically, run those two commands on a schedule (cron or a systemd timer), with `FOODABLE_VERSION` on a release line. Do not use a container updater such as Watchtower to replace the api: it restarts the container without running `migrate`, so the new code meets the old schema. Use one in notify-only mode (or Diun, or a watch on the GitHub releases) if you just want to know when a release is out.

## Connecting AI clients

MCP OAuth redirect URIs are allow-listed. These callbacks work without extra configuration:

- Claude (web, Desktop, mobile, Cowork): `https://claude.ai/api/mcp/auth_callback` and `https://claude.com/api/mcp/auth_callback`
- ChatGPT connectors: `https://chatgpt.com/connector/oauth/<callback_id>` and the legacy `https://chatgpt.com/connector_platform_oauth_redirect`
- Local clients (Claude Code, MCP Inspector, other loopback agents): `http://localhost`, `http://127.0.0.1`, or `http://[::1]` on any port and path

To allow another callback (for example a self-hosted bot), add its exact redirect URI to `ALLOWED_REDIRECT_URIS`.

## Railway

How production is deployed and rolled back: `deploy/railway/cutover.md`; what to check around a deploy: [deploy-checklist.md](./deploy-checklist.md).

A Railway deploy is four resources: a Postgres database and three services built from this repo's images, `caddy` (`deploy/Dockerfile.caddy`, the only one with a public domain), `api` (`deploy/Dockerfile.api`) and `web` (`deploy/Dockerfile.web`). The api and the web are reached only over Railway's private network (`api.railway.internal`, `web.railway.internal`), so the `X-Real-IP` they trust is always the one Caddy set.

`deploy/railway/railway.ts` is the project's infrastructure as code: the services, their Dockerfiles, health checks (`/readyz` on all three; Caddy's goes through the web to the api), region, and the api's start and pre-deploy commands. It declares no source and no custom domain (Railway's config cannot register one). Editing or pushing the file changes nothing on Railway. From the repo root, with Railway CLI 5.42.1 or newer and Node.js 22.6 or newer on `PATH` (the CLI evaluates the file with it):

```bash
railway config plan  --file deploy/railway/railway.ts --environment production   # what would change
railway config apply --file deploy/railway/railway.ts --environment production   # apply it
```

Read every plan before its apply: a plan that deletes a service, a database or a volume is wrong. While the file matches Railway the plan is a no-op.

**Deploying.** No service is connected to GitHub, so a push to `main` deploys nothing and Railway posts no commit status or GitHub deployment. Deploy from a clean checkout with `railway up --ci --service <service> --environment production`, the api first, then the web, then caddy: the upload is the repo root and Railway builds it with the service's `dockerfilePath`. `deploy/railway/cutover.md` is the runbook, with the backup and rehearsal a migration needs first and the rollback. (A fork may instead connect its repo in each service's Settings › Source for automatic deploys; Railway then reports a status on every commit.)

**In a fork**, set `REGION` in the file to your project's Railway region before the first plan. `scripts/conventions/railway-iac.test.ts` checks the file's shape; run `bun run test scripts/conventions/railway-iac.test.ts` before pushing. Or create the three services by hand with the same settings and leave the file alone.

**Postgres.** Add a database (New → Database → PostgreSQL). Turn on backups in its settings before the household has data in it. The api reaches it over the private network, so the database needs no public TCP proxy; add one only while you run `pg_dump`, `db:dryrun --data` or `db:import-postgres` from your own machine, and remove it afterwards.

**Pre-deploy command.** The api's is `python -m foodable_api.migrate`. Railway runs it in the new image before it switches traffic, and a failing migration stops the deploy while the old version keeps serving. That is what keeps schema and code in step: a migration and the code that needs it ship in the same commit, and the schema is always updated first. The web and Caddy have none.

**Variables.** The file manages none: set them on each service in Railway, and give each service only the names it reads (the header of `railway.ts` lists them, and `scripts/conventions/railway-iac.test.ts` checks the list):

| Service | Variables                                                                                                                                                                                                                                                                                                                                                          |
| ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| api     | `DATABASE_URL` (`${{Postgres.DATABASE_URL}}`, the private URL), `DATABASE_APP_URL`, `OAUTH_CLIENT_ID`, `OAUTH_CLIENT_SECRET`, `SESSION_SECRET`, `PUBLIC_ORIGIN`, `ALLOWED_REDIRECT_URIS`, `OFF_USER_AGENT`, `CLIENT_IP_SOURCE=x-real-ip`; optional `OFF_REGION` (`us`, `europe` or `all`), `FOODABLE_SIGNUP_POLICY`, `ALLOWED_ORIGINS`, `CLOUDFLARE_ORIGIN_SECRET` |
| web     | `API_URL=http://api.railway.internal:8080`, `PUBLIC_ORIGIN`, `CLIENT_IP_SOURCE=x-real-ip`; optional `ALLOWED_ORIGINS`, `CLOUDFLARE_ORIGIN_SECRET` (as on the api)                                                                                                                                                                                                  |
| caddy   | `API_UPSTREAM=api.railway.internal:8080`, `WEB_UPSTREAM=web.railway.internal:8080`, `TRUSTED_PROXIES=private_ranges 100.64.0.0/10` (Railway's edge reaches caddy from `100.64.0.0/10`; several ranges space separated)                                                                                                                                             |

`APP_ENV=production` and `PORT` come from the images; do not set `PORT`, Railway injects it. Set `FOODABLE_FLAGS` on the api only if you mean to override the owner's switches.

Give caddy a generated domain in its networking settings (or the custom domain below), set `PUBLIC_ORIGIN` on the api and the web to that `https://` origin with no trailing slash, then redeploy both.

**One-off commands in production.** The api's container has the Python environment and `DATABASE_URL`, so operator commands run there: `railway ssh -s api -- python -m foodable_api.cli merge-duplicate-foods` (add `--apply` after reviewing the dry run). The web's container has no database URL.

## Custom domain on Cloudflare

Optional. The generated `*.up.railway.app` domain is enough to go live. Cloudflare here is DNS and the proxy in front of Railway, not where the process runs.

1. In the Railway `caddy` service, open Networking and add a custom domain. Railway shows a CNAME target and a TXT record that proves you own the name.
2. In Cloudflare DNS, add both records. Proxy the CNAME (orange cloud). If you ever add a wildcard, its `_acme-challenge` record stays DNS-only (grey cloud).
3. Set SSL/TLS to **Full**. Flexible sends plain HTTP to Railway, and Railway redirects HTTP to HTTPS, so the browser loops. Full (strict) is also wrong for this setup: while Railway issues or renews the certificate it can briefly present the `*.up.railway.app` certificate, and strict mode answers 526. Full still encrypts the hop from Cloudflare to Railway. Source: [Railway's SSL troubleshooting](https://docs.railway.com/networking/troubleshooting/ssl).
4. If Railway stays on "Validating Challenges", turn the Cloudflare proxy off, wait until Railway shows the certificate as issued, then turn the proxy back on.
5. Set `PUBLIC_ORIGIN` on the api and the web to `https://your-domain` with no trailing slash, and redeploy both. OAuth metadata and the MCP icon URL follow that value.
6. Moving the domain to another service changes its DNS target: point the CNAME at the target the new service shows. `deploy/railway/railway.ts` declares no domain, so its plan stays unchanged.

Use a single-label name such as `food.example.com`. A deeper name (`app.food.example.com`) does not work through the orange cloud unless the zone has Cloudflare Advanced Certificate Manager. For that name, leave the record DNS-only.

## First-user flow

One deploy, one Postgres database. Sign-up policy is deploy config: set optional `FOODABLE_SIGNUP_POLICY` to `closed` (default), `invite`, or `open`. Unknown values log a warning and fall back to `closed`. With `closed`, the first user creates the household and further public sign-up stays closed. With `invite`, owners create single-use codes in Settings › Household › Invite codes; a new person enters the code once on the sign-in page and joins that household as a member. Codes are stored hashed, work once, and expire after 7 days; a sign-up that fails part way leaves the code unused and no account behind. On the sign-in page an existing account with a wrong password always gets "Wrong email, username or password.", a new email with no code is told a code is needed, and a new email with a bad, expired or used code is told so. With `open`, more than one household can exist: after sign-up a user without a household sees the create-household form. A person belongs to at most one household under every policy, and closed and invite deploys stay at exactly one household even when two creations race. `open` is experimental and must not be the default.

1. Open the site at `/` (or complete MCP OAuth at `/authorize`). There is no Google button. The first visit, while no user accounts exist, is email and password.
2. That first successful `/approve` **signs up** the first user. After any user exists, `/approve` only signs in. With `closed`, a second email is refused with "Wrong email, username or password."; a wrong password does not fall through to sign-up. If the database cannot answer (timeout, rate limit, outage) the page says to try again in a minute instead of blaming the password.
3. The first user is not in a household yet. `/` shows **Create household** (household name and your name) instead of the app. Submit it. That RPC creates the household and the caller as **owner**. Under `closed` and `invite` a second create fails.
4. Under `closed`, later people exist only when the owner adds them (under `invite` they can also join with a code). Members and the household bot token are managed only in **Settings › Household** (`/settings/household`) — add people there (email or username plus password). Members sign in with those credentials; a username member types just the username (it is stored as `<username>@household.invalid`). They cannot add people unless the owner makes them an **admin**, and only the owner rotates the household token. Every member can edit their own allergens, dislikes and rules under **Rules**.
5. The owner can make a member an admin (or back), hand ownership to another member (the old owner becomes an admin), or remove a person, from that person's page in Settings › Household: its Role row (the owner's is a drop-down) offers Member, Admin and Owner (a "Make … the owner?" confirm), and a red Remove row at the bottom asks to confirm. An admin manages the household beside the owner: name, location, time zone, stores, store rules, the weekly restock (Settings › Household › Restock day), everyone's rules, and adding people. An imported recipe is a draft until a person saves it, and a draft nobody saves is deleted 7 days after it was imported. The Household group's other rows open Stores, Fridge places (add and remove places, with the "Plurals are the same food" switch; removing a place says how many items go with it) and Recipe link readers (the TikTok and Facebook switches are the owner's, and clearing blocked links is for an admin too). Roles, removal, transfer and the bot token stay with the owner, who keeps ownership when they promote someone. Removing someone erases their login, tokens and personal nutrition history (the same path as `delete_account`); shared fridge, grocery, recipe and food data stays. If the owner deletes their account without handing over, an admin becomes owner, or else the member with the oldest account (trigger `household_members_promote_on_owner_leave`). An owner who is the last member leaves an empty household behind.
6. With the default `closed` policy, public registration stays closed after the founder exists. There is no invite link, no Google identity provider, and no auto-join if someone finds the URL. `POST /register` is MCP client registration, not a user sign-up path. Dynamic registration returns its own client id per registration, which is how a connected app is told apart in a member's connections; the deploy-wide `OAUTH_CLIENT_ID` is still accepted.

## Adding a usual

A usual is a plain food the household buys again and again (Eggs, Milk). Add one from the **+** on Kitchen › Usuals (the same round **+** sits on Fridge and Groceries; on a wide screen it is a labelled button). The **Add a usual** sheet has three ways in:

- **Scan:** point the camera at a barcode. Foodable looks the product up and asks **What is it?**: pick the plain food it belongs to, or name a new one (a new food needs a name). The product is filed under that food and becomes its usual product. A product with no brand and the name of a food you have is that food, and is added as it is.
- **Search:** pick a food already in the catalog. It is added as it is.
- **Type it:** for something with no product to scan. Give a name and calories, protein, carbs and fat per 100 g, per 100 ml or per serving (in g or ml). A barcode the lookup did not find is kept, so the next scan knows it.

A food added with a product stays a usual while it has a product: take the last product away and it leaves the list. A food added as it is (Search, Type it, or a scan of a plain food) stays until it is removed from Usuals; removing it clears its products and schedule from the list but keeps the food.

Connect an agent at `https://your-host/mcp` with the household account.
