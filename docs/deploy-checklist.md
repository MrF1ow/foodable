# Deploy checklist

The entry page for moving the household's deploy from the single Bun server to the three services (caddy, the api, the web). The steps themselves, their checks and the rollback are in [`deploy/railway/cutover.md`](../deploy/railway/cutover.md), and only there: this page holds what comes before and after it. Variables, migrations and the first-user flow are in [self-hosting.md](./self-hosting.md).

The owner runs the cutover. An agent runs no `railway` command, no apply and nothing against production without the owner's yes for that exact step.

## Before

`cutover.md` holds every step with its check, the backup (its step 5) and the rehearsal (its step 6) included. This page adds only what it leaves out.

- [ ] **The owner's go for Prepare.** The owner reads the prepare plan (`cutover.md` step 1, "Check the plan") and says go or no-go. No step of `cutover.md` starts without it.
- [ ] **The owner's go for Merge day.** Once `cutover.md` step 5 (back up) and step 6 (rehearse) are done, the owner reads the dump's size and the rehearsal's "dry run passed" and says go or no-go for step 7. A no-go stops there: nothing has changed for the household yet.
- [ ] **Tell the household** before step 7: nobody uses the app, old or new, from step 7 until step 10 passes ("Writers stopped" in `cutover.md` says why), scheduled agents are paused, and afterwards everyone signs in once more (the api keeps sessions in Postgres and does not read the old server's cookie) and reconnects any agent that asks.
- [ ] No security-definer function in `public` is executable by a client role. Every row must be `f` / `f`:

    ```sql
    select p.proname,
           has_function_privilege('anon', p.oid, 'execute') as anon,
           has_function_privilege('authenticated', p.oid, 'execute') as authenticated
    from pg_proc p join pg_namespace n on n.oid = p.pronamespace
    where n.nspname = 'public' and p.prosecdef order by 1;
    ```

## The cutover

Follow [`deploy/railway/cutover.md`](../deploy/railway/cutover.md) from "Prepare" to "Tidy up", one step at a time, each check passing before the next step. Its "Rollback" section is the way back at any point.

## After

`cutover.md` step 14 already checks `/readyz`, the owner's sign-in, the pages, `/mcp` in both eras with the household token and the visitor's address. These are the household-wide checks it leaves out.

- [ ] **Every member's agents.** Each member's connectors (Claude, ChatGPT, Claude Code, Grok) still list the tools at `https://<domain>/mcp`: 103 with production's flags (107 once the owner switches `mcp-share-links` on in Settings › Flags). Reconnect any that asks to sign in again.
- [ ] **Bots.** A bot with the household token (`Authorization: Bearer nt_hh_…`) still answers, passing `user_id` for the person it acts for.
- [ ] **Sign-in edge cases.** A username member signs in with just the username; a second sign-up attempt at `/` gets "Wrong email, username or password." under the `closed` policy.
- [ ] **Roles.** As a member (not the owner), adding a person and rotating the token in Settings › Household are both refused. An admin can add a person but cannot rotate the token.
- [ ] **Barcode.** `lookup_barcode` on a real product returns data, which proves `OFF_USER_AGENT` reached the api.
- [ ] **Retire the old service** only once the new stack has run for a while and a backup taken after the cutover is verified: the stopped `foodable` service is the rollback until then. Removing it is the owner's call.

### Walk

Run this on the live site with two members.

- [ ] **Foods.** On `/settings/household/items`, save **Eggs** with grams per each and calories per 100 g. Save **Toast** the same way.
- [ ] **Food-backed meal.** On `/`, log a breakfast of 2 Eggs (each) and 1 Toast (each). Expect the meal total to equal the sum of the item snapshots.
- [ ] **Snapshot.** Change the egg calories on `/settings/household/items`. Expect the logged breakfast to keep the old total.
- [ ] **Recipe to grocery.** On `/recipes`, save a recipe that uses eggs, then add it to the grocery list. Expect only what is not already stocked to be added.
- [ ] **Put away.** On `/kitchen/groceries`, check that line and put it away. Expect `/kitchen/fridge` to show the new stock. Clearing checked lines does not stock the fridge.
- [ ] **Cook.** Cook the recipe for both members with meals logged. Expect the fridge count to drop and two meals to appear, one per member. Short stock is reported and the fridge never goes negative; with two lots of the same food, the earlier expiry is used first.
- [ ] **Eat and toss.** On `/kitchen/fridge`, eat one item and toss another. Expect eating to also log a meal.
- [ ] **Export.** Run `export_all_data`, and export from Settings. Expect the ZIP to hold `meals.csv`, `meal_items.csv`, `water.csv`, `weight.csv`, `goals.csv`, `goal_days.csv`, `profile.csv` and `README.txt`, and the link to download once through `/exports/…`.
- [ ] **Widgets.** `list_grocery_lines` and `get_fridge` render their cards in a widget-capable client.

## Upgrade note: local checkouts and one-off commands

After pulling the split onto an existing checkout:

- Run `bun install` (the workspaces changed), `uv sync --directory apps/api` (the api's environment; install [uv](https://docs.astral.sh/uv/) first), `bun run gen:all` and `bun run widgets:build`.
- `bun run db:migrate` now runs the api's Python runner through uv.
- A local service that ran `bun src/index.ts` from the repo root must run `bun run start` from the repo root: that is the web, which needs the api running too. Run the api as a second service from the repo root: `PORT=8000 uv run --frozen --directory apps/api --env-file ../../.env python -m foodable_api.serve` (the web's default `API_URL` is `http://localhost:8000`). Moving the service's working directory into `apps/web` does not work: `.env` and the root scripts live at the repo root.
- In production, operator commands run in the api service, whose image has the Python environment and `DATABASE_URL`: `python -m foodable_api.cli merge-duplicate-foods` (over `railway ssh` into the api), `python -m foodable_api.migrate --list`. On the old `foodable` service, while it is the rollback, one-off scripts run as `cd /app && bun run <root script>`.
