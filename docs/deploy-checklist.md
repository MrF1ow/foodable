# Deploy checklist

What to check around a production deploy. The deploy itself, its checks and the rollback are in [`deploy/railway/cutover.md`](../deploy/railway/cutover.md), and only there: nothing deploys on merge, the owner deploys by hand with `railway up`. Variables, migrations and the first-user flow are in [self-hosting.md](./self-hosting.md).

An agent runs no `railway` command and nothing against production without the owner's yes for that exact step.

## Before

- [ ] **The owner's go.** When the deploy adds a migration, `cutover.md` step 1 (back up) and step 2 (rehearse) are done, and the owner reads the dump's size and the rehearsal's "dry run passed" and says go or no-go.
- [ ] **Tell the household** when a deploy may sign people out or needs agents reconnected.

## Deploy

Follow [`deploy/railway/cutover.md`](../deploy/railway/cutover.md) ("Deploy"), one step at a time, each check passing before the next. Its "Rollback" section is the way back at any point.

## After

`cutover.md` checks `/readyz` after each service. These are the household-wide checks it leaves out, for a deploy that changes them.

- [ ] **Every member's agents.** Each member's connectors (Claude, ChatGPT, Claude Code, Grok) still list the tools at `https://<domain>/mcp`: 100 with production's flags (104 once the owner switches `mcp-share-links` on in Settings › Flags). Reconnect any that asks to sign in again.
- [ ] **Bots.** A bot with the household token (`Authorization: Bearer nt_hh_…`) still answers, passing `user_id` for the person it acts for.
- [ ] **Sign-in edge cases.** A username member signs in with just the username; a second sign-up attempt at `/` gets "Wrong email, username or password." under the `closed` policy.
- [ ] **Roles.** As a member (not the owner), adding a person and rotating the token in Settings › Household are both refused. An admin can add a person but cannot rotate the token.
- [ ] **Barcode.** `lookup_barcode` on a real product returns data, which proves the copy is ready. The volume had at least 3 GB free before the first import (the `us` copy takes about 1.7 GB; the self-hosting guide's "Disk space" has the breakdown), and the log shows `off-sync: full import region=us kept=…` (the self-hosting guide lists every `off-sync` line).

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
- In production, operator commands run in the api service, whose image has the Python environment and `DATABASE_URL`: `python -m foodable_api.cli merge-duplicate-foods` (over `railway ssh` into the api), `python -m foodable_api.migrate --list`.
