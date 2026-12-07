# Cutover: from the one `foodable` service to caddy, api and web

The order to apply `deploy/railway/railway.ts` in, once, when the split PR merges. Every step has a check; do not start a step until the one before it passed. The owner runs it. An agent runs no `railway` command and no apply here without the owner's yes for that exact step.

Today production is the single `foodable` service, built from the root `Dockerfile` on main. After the cutover the household reaches caddy, which sends `/mcp`, `/api/v1`, sign-in and OAuth to the api and every page to the web. The old service stays, stopped, as the rollback.

## The five stages

`STAGE` at the top of `railway.ts` picks what an apply declares:

|                     | `STAGE = "prepare"` (committed)                    | `STAGE = "cutover"`                         | `STAGE = "live"` | `STAGE = "rollback-prepare"`                            | `STAGE = "rollback"`         |
| ------------------- | -------------------------------------------------- | ------------------------------------------- | ---------------- | ------------------------------------------------------- | ---------------------------- |
| caddy, api, web     | 1 replica each, deploy from main, no custom domain | the same, and caddy holds `food.mrflow.dev` | the same         | the same as cutover: serving, caddy holds the domain    | 0 replicas, no custom domain |
| api pre-deploy      | `python -m foodable_api.migrate`                   | the same                                    | the same         | `echo rollback stage: migrate skipped` (a no-op)        | the same no-op               |
| api background jobs | off (`env FOODABLE_JOBS=off …`)                    | off                                         | on               | off                                                     | off                          |
| old `foodable`      | holds the domain, 1 replica, serving               | no domain, 0 replicas (stopped, kept)       | the same         | no domain, 1 replica (starts once the rows are deleted) | holds the domain, 1 replica  |

One apply moves one stage, in these orders and no other:

- Forward: `prepare` → `cutover` → `live`. The old service stops in one apply and the api's jobs start in the next, after step 12 has seen the old deployment gone: the old jobs take no lock, so two job runners must never share the database.
- Back from the cutover: `live` → `cutover` → `rollback-prepare` → `rollback`. The jobs go off first; the new stack keeps serving the domain while the api's migrate becomes a no-op, the ledger rows go and the old service comes back healthy; only then does the domain move back. The household sees no gap but the domain move.
- Back before the cutover: `prepare` → `rollback`. The old service still holds the domain and serves throughout.
- Re-cutover: `rollback` → `prepare` → `cutover` → `live` (Rollback step 7).

Apply with Railway CLI 5.42.1 or newer, from the repo root of a checkout:

```sh
railway config plan  --file deploy/railway/railway.ts
railway config apply --file deploy/railway/railway.ts
```

Read every plan before its apply. A plan that deletes a service, a database or a volume is wrong: stop.

## Writers stopped

Both data snapshots (steps 7 and 10) are taken with the writers stopped, so `db:check-data` must diff empty:

- Nobody uses the app, old or new, from step 7 until step 10 passes. Tell the household, and pause any agent that calls Foodable on a schedule (its writes would move step 10's diff). Your own checks in step 9 are fine: a sign-in writes only sessions, rate-limit counters and `users.last_seen_at`, which `db:check-data` leaves out, as long as no password is still a legacy bcrypt hash (step 7 checks: the first sign-in on one rewrites `users.password_hash`, which is household data and stays in the check).
- The api's jobs are off (prepare stage).
- The old service's jobs touch no household table in that window. Its restock runner is the only one that could: on **any** day, not only the restock day, it runs once the household's local time passes the restock time (it checks every 15 minutes), and every run stamps `households.household_preferences` (`restock.lastRunOn`), even when it adds nothing. That column also holds the household's real settings, so it stays in the check. Step 7 therefore starts only once today's restock has already run (or restock is off), and step 10 finishes the same day, before the next day's restock time. Recipe drafts, which the draft sweep deletes, are left out of the check. Every other job writes only the operational tables `scripts/db-check-data.ts` leaves out.

## Prepare (before the merge)

1. **Apply the prepare stage** from a checkout of the PR head, with `STAGE = "prepare"` as committed.
    - Check the plan: three services added (caddy, api, web); no domain moves; `foodable` keeps its domain and 1 replica; nothing destroyed.
    - After the apply: the three new services' first builds fail (main has no `deploy/` yet). That is expected. `curl -fsS https://food.mrflow.dev/health` still answers `ok` from the old service.
2. **Turn off the old service's automatic deployments by hand.** In `foodable` › Settings › Source, click **Disable** under automatic deployments. The SDK has no field for this (`railway.ts` explains), so no apply can do it.
    - Check: the setting shows automatic deployments disabled. Look again after every later apply, and disable it again if an apply turned it back on.
3. **Set the unmanaged variables** on caddy, api and web, as the header of `railway.ts` lists; each service gets only the names it reads. Copy the values from `foodable`'s variables: on the api `OAUTH_CLIENT_ID`, `OAUTH_CLIENT_SECRET`, `SESSION_SECRET`, `OFF_USER_AGENT`, `ALLOWED_REDIRECT_URIS`, and when `foodable` has them `FOODABLE_SIGNUP_POLICY` (unset falls back to closed sign-up), `ALLOWED_ORIGINS` (also on the web) and `CLOUDFLARE_ORIGIN_SECRET` (also on the web); `PUBLIC_ORIGIN=https://food.mrflow.dev` on both; `DATABASE_URL` and `DATABASE_APP_URL` on the api as `foodable` has them. The web gets no session, OAuth or database secret: it reads none. On caddy start with `TRUSTED_PROXIES=private_ranges` (step 9 checks it). Do not copy `FOODABLE_FLAGS` unless you mean it: the old service ignored it.
    - Check: compare `foodable`'s variable names with each new service's, names only (the `grep` keeps only the name, so no value reaches the terminal):

        ```sh
        for s in foodable api web caddy; do
          railway variables --service "$s" --environment production --kv \
            | grep -oE '^[A-Z_][A-Z0-9_]*=' | grep -v '^RAILWAY_' | sort > "vars-$s.txt"
        done
        diff vars-foodable.txt vars-api.txt; diff vars-foodable.txt vars-web.txt
        ```

        Every name `foodable` has and the api lacks is a decision, not an accident: either set it on the api, or it is one the api does not read (the header's api list is every name it does). The same for the web against the header's web list. Each new service has every name its header list gives (the optional ones when `foodable` has them). The api and the web refuse to boot without `CLIENT_IP_SOURCE`, so a missing one shows as a failed deploy, not a quiet fallback. Delete the `vars-*.txt` files afterwards.
4. **Give caddy a Railway-generated domain** (caddy › Settings › Networking › Generate Domain) for the checks in step 9.

## Merge day

5. **Back up.** A full `pg_dump` of production (`docs/self-hosting.md`, Upgrading), kept off the repo.
6. **Rehearse.** `bun run db:rehearse` on the PR head: "dry run passed".
7. **Snapshot before.** Writers stopped from here (see above). Start only when both of these hold:
    - **Today's restock has already run, or restock is off.** `get_household_config` shows `restock_last_run_on` = today's date in the household's time zone, or `restock_enabled` false; Settings › Household › Restock day says "Last ran" today. Otherwise the old service's restock runner can stamp `households` between this snapshot and step 10's and fail the diff of a healthy cutover; wait until it has run (up to 15 minutes after the restock time).
    - **No legacy password hash.** In `psql` on production (the Postgres service's `railway ssh`, as for step 5's dump), `select count(*) from users where password_hash like '$2%';` is `0`. A sign-in on a bcrypt hash rewrites it (on the old service and on the api alike), and `users.password_hash` stays in the check. If it is not 0, `select email from users where password_hash like '$2%';` lists who: each of them signs in once on `https://food.mrflow.dev` (still the old service) now, and the count is 0 again.

    `db:check-data` needs bun and the private network: run it in the old `foodable` container, which has both. It reads as the role in `DATABASE_URL`, which sees every row; it refuses a role row level security binds (`DATABASE_APP_URL`'s), whose every table would read as empty. The script imports nothing but bun, so it can be streamed in:

    ```sh
    B64=$(base64 -w0 scripts/db-check-data.ts)
    railway ssh -s foodable -e production -- \
      "echo $B64 | base64 -d > /tmp/db-check-data.ts && printf '%s' \"\$DATABASE_URL\" | bun /tmp/db-check-data.ts --url -" > before.json
    ```

    - Check: `before.json` is JSON with one entry per household table, and `households` has `rows` of 1 or more. (Confirm this command on the rehearsal environment first; if `railway ssh` cannot run it, open an interactive `railway ssh` and paste the same lines.)

8. **Merge the PR.** Railway builds caddy, api and web from main; the api's pre-deploy (`python -m foodable_api.migrate`) applies the two new tables. `foodable` does not build (automatic deployments are off; if it builds anyway, the build fails without a root `Dockerfile` and its running deployment stays).
    - Check: caddy, api and web are Active in Railway, each past its healthcheck (`/readyz` for all three: caddy and the web wait on the api's). The api's log says `FOODABLE_JOBS=off: no background job runs here`. `https://food.mrflow.dev/health` still answers from the old service. On this first deploy the web and caddy may fail their healthcheck while the api is still building and migrating (their `/readyz` waits on it): once the api is Active, redeploy whichever failed.
9. **Verify on caddy's generated domain** (`$G` below). Railway's edge reaches caddy directly there, with no Cloudflare in between.
    - `curl -fsS https://$G/readyz` answers `ok` (through caddy and the web to the api).
    - Sign in at `https://$G/login` from your phone on mobile data. The sign-in then sends the browser to `https://food.mrflow.dev/`, because `PUBLIC_ORIGIN` names it, and that is still the old service: do not check anything there. Go back to `https://$G/` (the session cookie is on `$G`), check the address bar shows `$G`, and open Today, Kitchen, Recipes and Settings, checking the address bar again on each. (If sign-in there is refused as cross-origin, run this check on the rehearsal environment instead and note it.)
    - `/mcp` in both eras, with the household bot token as the bearer (`T` below; keep it out of anything you paste). With no token both answer 401. The `2025-11-25` era: an `initialize` and a `tools/list`. The `2026-07-28` era refuses a request without its headers and `params._meta` (HTTP 400); this is the request the api's own test client sends:

        ```sh
        curl -sS https://$G/mcp \
          -H "authorization: Bearer $T" \
          -H 'accept: application/json, text/event-stream' \
          -H 'content-type: application/json' \
          -H 'mcp-protocol-version: 2026-07-28' \
          -H 'mcp-method: tools/list' \
          --data-binary @- <<'EOF'
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": {
          "io.modelcontextprotocol/protocolVersion": "2026-07-28",
          "io.modelcontextprotocol/clientCapabilities": {}}}}
        EOF
        ```

        Each answers 200 with 103 tools (production's flags).

    - **The visitor's address.** Each request is one caddy log line with `remote_ip` (the peer: Railway's edge) and `client_ip` (the visitor caddy settled on), both cut to /24 or /48. Find your phone's sign-in: `client_ip` must be your phone's public network, not the same address as `remote_ip`. If they match, `TRUSTED_PROXIES` does not cover the edge: add the range `remote_ip` is in, space separated (`private_ranges 100.64.0.0/10` when it starts with 100.64 to 100.127; a comma list fails caddy's boot), redeploy caddy, and check again. Then read the api's sign-in rate-limit keys, which hold the whole address the api settled on:

        ```sh
        railway ssh -s api -e production
        # inside the api container:
        python - <<'EOF'
        import os, psycopg
        with psycopg.connect(os.environ["DATABASE_URL"]) as db:
            for (key,) in db.execute("select key from public.rate_limit_buckets where key like 'auth:%' order by window_start desc limit 5"):
                print(key)
        EOF
        ```

        The newest key is `auth:<your phone's public address>` (an IPv6 address shows as its /64). Do not cut over until both pass: otherwise every visitor shares one address and one person's failed sign-ins lock the whole household out.

10. **Snapshot after**, the same way as step 7, into `after.json`.
    - Check: `diff before.json after.json` prints nothing. A non-empty diff means stop: do not cut over; find which table moved and why, and if household data was lost, restore it from step 5's dump. Then take the Rollback below from its step 2, the before-the-cutover way (the stage is still prepare, so the jobs are already off and the old service still holds the domain): the merge has already written the two new ledger rows, and the old service's next deploy would refuse them.

## Cutover

11. **Apply the cutover stage.** Set `STAGE = "cutover"` in the checkout, plan, apply.
    - Check the plan: caddy gains `food.mrflow.dev`, `foodable` loses it and goes to 0 replicas, the api is unchanged (its jobs stay off), nothing destroyed.
    - DNS: if caddy's Networking settings show a different DNS target for the domain than `foodable` had, update the record at the DNS host. Wait until Railway shows the domain verified with a certificate.
12. **Check the old service stopped.** `foodable` › Deployments shows no running deployment. If one still runs (for example because the replica change started a deployment of its own), remove it by hand (⋯ › Remove); it stays in the history for the rollback to redeploy (confirm on the rehearsal environment that a removed deployment can be redeployed). No job runs anywhere until step 13, so take the minutes this needs, but do not leave it for hours: reminders and the restock wait on step 13.
13. **Apply the live stage**, only once step 12 passed. Set `STAGE = "live"`, plan, apply.
    - Check the plan: only the api's start command changes, switching its jobs on; nothing destroyed.
    - Check: the api's new deployment is Active, its log no longer has the `FOODABLE_JOBS=off` line and shows its jobs' first lines.
14. **Check the new stack on the real domain.** `food.mrflow.dev` is behind Cloudflare's proxy, so what caddy sees differs from step 9.
    - `curl -fsS https://food.mrflow.dev/readyz` answers `ok`.
    - Sign in at `https://food.mrflow.dev` (everyone signs in once more) from your phone on mobile data, and repeat step 9's page and `/mcp` checks there. Reconnect agents that ask to.
    - **The visitor's address behind Cloudflare.** Caddy's `client_ip` for your phone's request is now a Cloudflare network (such as 104.16.x, 172.64.x, 162.158.x or 2606:4700:…), not your phone: Railway's edge sets X-Real-IP to the Cloudflare server that connected to it. That is expected and is not the check. The check is the api's key: read its sign-in keys from `rate_limit_buckets` as in step 9. The newest is `auth:<your phone's public address>`, which the api takes from `CF-Connecting-IP` because the request came from a Cloudflare address carrying the origin secret (`CLOUDFLARE_ORIGIN_SECRET`, sent by Cloudflare's request header rule as `x-foodable-origin-secret`). If the key is a Cloudflare address, that secret does not match on the api or the web: fix the variable, redeploy them, and check again; if it cannot be fixed, roll back.
15. **Tidy up.** Open a small PR that commits `STAGE = "live"`, with the committed-stage test in `scripts/conventions/railway-iac.test.ts` changed to match, so the file in git matches what Railway runs (until it merges, do not apply the file from main: it still says prepare). Remove caddy's generated domain. Revoke the repository's `RAILWAY_TOKEN` Actions secret, which no workflow uses any more.

## Rollback

Back to the old service, keeping every write made since, with no gap for the household but the domain move. The order is the point:

- The api migrates as its pre-deploy on every deploy: an apply that changes it, and any push to main. A migrate after the two new ledger rows are deleted writes them back, and the old service's pre-deploy (`bun run db:migrate`) then refuses to start (`Migration history diverged`). So the api's pre-deploy becomes a no-op before the rows go.
- The old service's pre-deploy refuses while the rows are there. So the new stack keeps serving the domain until the rows are gone and the old service is back and healthy; only then does the domain move.
- Two job runners must never share the database: the api's jobs go off before the old service starts.

1. **Jobs off first.** Only from the live stage; from cutover or prepare go to step 2. Set `STAGE = "cutover"`, plan (only the api's start command changes, its jobs off), apply.
    - Check: the api's new deployment is Active and its log says `FOODABLE_JOBS=off: no background job runs here`.
2. **Make the api's migrate a no-op, keeping the new stack serving.**
    - From cutover: set `STAGE = "rollback-prepare"`, plan, apply. Check the plan: the api's pre-deploy becomes `echo rollback stage: migrate skipped`, `foodable` goes to 1 replica without a domain, caddy keeps `food.mrflow.dev`, caddy, api and web stay at 1 replica, nothing destroyed. Wait until the api's new deployment is Active and api › Settings shows the `echo` pre-deploy. `food.mrflow.dev` keeps answering from the new stack throughout. If `foodable` started a deployment on this apply, its pre-deploy fails (the rows are still there) and it does not go live. That is expected: step 4 redeploys it.
    - Before the cutover (step 10's stop, the stage is prepare): set `STAGE = "rollback"`, plan, apply. Check the plan: caddy, api and web go to 0 replicas, the api's pre-deploy becomes the `echo`, `foodable` keeps its domain and 1 replica, nothing destroyed. Wait until caddy, api and web show no running deployment and nothing building or deploying, and api › Settings shows the `echo` pre-deploy. The old service serves throughout.
    - From here a push to main may still build and deploy the api, but its pre-deploy is the `echo`, not migrate.
3. **Delete the two new ledger rows**, only once step 2 has settled, in `psql` on production (the Postgres service's `railway ssh`, as for step 5's dump). The tables stay; nothing old reads them:

    ```sql
    delete from foodable_migrations.schema_migrations
    where version in ('20261201100000', '20261201100100');
    ```

    - Check: `DELETE 2` (or `DELETE 0` if they were already gone), and the same `select` on those two versions returns no rows.
    - From here the new stack's `/readyz` answers 503 (its ledger is behind its files), while its pages, sign-in and `/mcp` keep serving: the platform checks health only when a deployment starts, so the running ones stay. Redeploy nothing of the new stack until step 5.

4. **Redeploy the old service** if it has no running deployment (Deployments › its last successful one › ⋯ › Redeploy): the same image, with its pre-deploy, which now finds a file for every recorded version. Before the cutover it is still running and needs nothing.
    - Check: the redeploy is Active in `foodable` › Deployments (it passed its pre-deploy and its `/health` healthcheck), and its log shows its jobs starting. It has no domain yet; the household is still on the new stack, whose jobs are off.
5. **Move the domain back**, only once step 4 passed. From rollback-prepare: set `STAGE = "rollback"`, plan, apply (before the cutover, step 2 already applied it: go to step 6). Update DNS back if step 11 changed it.
    - Check the plan: the domain goes to `foodable`, caddy, api and web go to 0 replicas, the api's pre-deploy stays the `echo`, nothing destroyed. Wait until caddy, api and web show no running deployment and nothing building or deploying.
    - Check: `curl -s -o /dev/null -w '%{http_code}\n' https://food.mrflow.dev/readyz` prints `404` (the old service has no `/readyz`; the new stack answers 200 or 503 there), `https://food.mrflow.dev/health` answers `ok`, and sign-in works.
6. **Stay at the rollback stage** until the re-cutover: apply no other stage and not the file from main.
7. **Re-cutover** later, in this order, so every step's check can pass (the ledger rows come back before anything checks them):
    1. Step 5: back up.
    2. Step 7: snapshot before, with its two gates.
    3. In step 8's place, apply `STAGE = "prepare"`: caddy, api and web come back at 1 replica without the domain, and the api's pre-deploy migrates again, putting the two ledger rows back (both files are idempotent). `foodable` keeps the domain and serves; do not redeploy it from here (its pre-deploy would refuse the rows again). Check: the api's new deployment is Active (its `/readyz` passes only with every file in the ledger), and step 3's `select` on the two versions returns both.
    4. Step 6: `bun run db:rehearse` on the checkout now answers `nothing pending` (the rows are back), which is its pass here.
    5. Step 4 again if step 15 removed caddy's generated domain, so step 9 has `$G`.
    6. Then on from step 9.

While rolled back (from step 3 until the re-cutover's apply of prepare), `bun run db:rehearse` fails: production's dump copies rows into `feature_flag_values`, which still exists, but the throwaway baseline built from the ledger has no such table (`relation "public.feature_flag_values" does not exist`). That is expected until the re-cutover puts the two ledger rows back; do not rehearse another migration in between.
