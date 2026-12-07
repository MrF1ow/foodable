# The migration runner and dryrun

Read this before changing `apps/api/foodable_api/migrate/`, `db/bootstrap.sql`, `scripts/migration-dryrun.ts` or its fixture, or when `db:migrate` / `db:dryrun` / the migrations job fails. The rules every new migration follows (the contract marker, RLS and grants) stay in `CLAUDE.md` ("Migrations") and the `foodable-migration` skill; the file name follows the Migrations row of the Naming table in `CONTRIBUTING.md`.

## `db:migrate`

Schema lives only in `db/migrations/`. Apply it with `bun run db:migrate` (`--list` prints `applied  <file>` and `pending  <file>` lines and changes nothing). It runs `python -m foodable_api.migrate [--list] [--dir PATH]` in `apps/api` through uv (`uv sync --directory apps/api` once), on the `DATABASE_URL` of the shell or the repo's `.env` (`scripts/lib/pg/python-migrate.ts` is the Bun wrapper). The api image runs the same module as compose's `migrate` service and as the api's Railway pre-deploy (`deploy/railway/railway.ts`). The runner reads only `DATABASE_URL`, the owner's: the app role cannot run DDL.

The runner (`apps/api/foodable_api/migrate/`; `runner.py` is the interface, `ledger.py` the history table, `sql_text.py` the splitter behind the transaction guard):

- takes `pg_advisory_lock(hashtextextended('foodable:migrate', 0))` for the whole run, so a second runner logs "waiting for another migration run to finish", then finds nothing pending. It reads the ledger only after it holds the lock. The wait is not bounded (the holder may be a healthy long backfill, and a timeout would fail the deploy behind it), but a holder that vanished is: the session sets `tcp_keepalives_idle/interval/count` to 30/10/3 so the server drops a dead idle client, and its lock, in about a minute, `tcp_user_timeout` to 60000 ms for data the backend sent that is never acknowledged, and `client_connection_check_interval` to 2000 ms so a backend busy in a statement whose runner was killed notices the closed client, cancels the statement, rolls the file back and frees the lock within seconds (a busy backend does not read its socket, so the TCP settings alone would leave it holding the lock until the statement ends). A server that refuses one of these settings logs a warning and the run continues. The connection string gets the same libpq `keepalives_*` unless the URL sets its own. `--list` takes no lock;
- renames a `supabase_migrations` history to `foodable_migrations` (never on `--list`), and refuses when both exist;
- refuses a recorded version with no file ("Migration history diverged"), before it applies anything (a legacy `supabase_migrations` history is already renamed by then);
- refuses a pending file with `begin`, `commit`, `rollback`, `abort`, `end`, `start` or `prepare transaction` at the top level, before it applies any file. A dollar-quoted body may hold them;
- runs `db/bootstrap.sql` when the `auth` schema is missing (the roles, `auth.users`, `auth.uid()` and `storage` stubs the early, Supabase-era migrations expect);
- applies each pending file as one simple query in its own transaction, with its `foodable_migrations.schema_migrations` row (`version`, `name`, and `statements = ARRAY[<file text>]`) inside it. The text is the file's bytes decoded as UTF-8, line endings kept, one leading BOM dropped (as `Bun.file().text()` does);
- refuses two files that share a 14-digit version, naming both, before it applies anything (`--list` refuses too). The ledger is keyed by version, so the second file would otherwise run under the first one's row and be lost. `migration-safety` refuses it in CI first, for two new files in one PR (rule `duplicate`) and for a new file at or before a version already on main (rule `timestamp`);
- prints one `error: …` line and exits 1 for a `--dir` that does not exist or any other `OSError`, never a traceback, and on Ctrl-C prints `error: interrupted` and exits 130 (the file in flight rolls back);
- refuses a file that is not valid UTF-8. This is a known difference from the Bun runner, which replaced the bad bytes with U+FFFD and applied the file anyway. Refusing is deliberate: a mangled byte must never reach the schema or the ledger;
- ends with `discard all`, so a session setting a file made does not outlive the run.

Known limit, shared with the Bun runner: the transaction guard (`sql_text.py`, and its twin `splitSqlStatements` in `scripts/lib/pg/migrate.ts`) does not see a `commit` that follows an identifier containing `$$`. In `select a$$b$$; commit` it reads `$b$` as the start of an unterminated dollar quote, so the `commit` is hidden and the file is not refused. No file in `db/migrations/` does this, and the splitter is deliberately left as it is; do not write an identifier with `$$` in a migration.

`scripts/lib/pg/migrate-python.test.ts` proves the Python runner writes the ledger and schema the Bun runner wrote for the same files, and that each reads the other's ledger. The Bun runner (`scripts/lib/pg/migrate.ts`) stays only to migrate the TS test databases (`scripts/lib/pg/migrated.ts`); nothing in a deploy runs it.

## Rolling back the cutover

A migration that is only tables, policies and grants must be re-runnable (`create table if not exists`, a policy created only when missing, repeatable grants). The split's two migrations (`site_sessions` and `feature_flag_values`) are, so rolling the cutover back is: make the api's pre-deploy a no-op, delete their two ledger rows (the tables stay; nothing old reads them), and redeploy the old service, whose runner then stops refusing an unknown version. A later cutover applies both files again, harmlessly. Do it only in the order of `deploy/railway/cutover.md` ("Rollback"): a migrate that runs after the rows are deleted writes them back, and the old service's pre-deploy refuses them again. `migrate-python.test.ts` runs the ledger half of that path with two throwaway files.

## `db:dryrun`

Before pushing, run `bun run db:dryrun`. It needs `initdb`, `pg_ctl`, `psql` (set `PG_BIN` if they are not on `PATH`) and `uv` with the api's dependencies (`uv sync --directory apps/api`). It:

1. starts a throwaway local Postgres;
2. applies every migration older than `DEFAULT_PENDING_FROM` in `scripts/migration-dryrun.ts` with the Python runner, as the baseline production already has (the runner loads the bootstrap itself, and records those files in the ledger);
3. loads `scripts/migration-dryrun/seed.sql`;
4. applies the pending migrations with the runner, one transaction per file, stopping at the first failure, as `db:migrate` does;
5. asserts `check.sql` plus a re-run no-op.

The runner takes a folder, so the script gives it folders of links to the first N files ("the database as it stands"), never copies. The re-run of the backfills happens just before `RERUN_BEFORE` (the identity contract, `20261031180000_phase8_contract.sql`), because they read columns it drops; the pending files go in two runs around it.

`--data <file>` swaps the fixture for a data-only production dump (`pg_dump "$DATABASE_URL" --data-only --schema=public -f prod-data.sql`), and then `--pending-from <version>` must name the first migration production has not applied.

Leave `DEFAULT_PENDING_FROM` where it is: the fixture is written against the schema before it, and every later migration (including new ones) runs on top of the fixture.

`bun run db:rehearse` runs the same dryrun on a copy of production's data, through `railway ssh` or from a database this machine reaches (`printf '%s' "$URL" | bun run db:rehearse --from-url -`); see "Rehearsing migrations on a production copy" in `docs/self-hosting.md`. It checks for `uv` before it dumps anything.

## The migrations job

Once a migration is on main, the migrations job (`scripts/migration-safety.ts`) treats it as applied. Editing, renaming or deleting it fails CI. The one exception `scripts/migration-safety/check.ts` allows is an unchanged move from the old `supabase/migrations/` folder to `db/migrations/` under the same name. The escape is the manual checks-ruleset bypass (disable that ruleset, merge, turn it back on), not a label.

The same check judges the name of every added or renamed file: `db/migrations/<14 digits>_<verb>_<object>.sql` in snake_case, the verb one of `create`, `add`, `backfill`, `drop`, `alter`, `rename`. A name that fails either part gets the one message that names both. Files already on main keep their names.

The job installs uv, Python 3.14 and the api's dependencies (`uv sync --frozen --directory apps/api`) because its dry run applies the files with the Python runner. Its name stays `migrations`: it is a required check.
