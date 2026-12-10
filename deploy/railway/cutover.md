# Deploying production by hand

Production (Railway project `foodable`, environment `production`) is caddy, api and web beside Railway Postgres. No service is connected to GitHub: a merge to main deploys nothing, and Railway posts no commit status or GitHub deployment. Railway still runs, watches and restarts what is deployed (logs, metrics, healthchecks). The owner deploys with `railway up`; an agent runs no `railway` command here without the owner's yes for that exact step.

`railway.ts` is the services' settings (Dockerfile, healthcheck, region, the api's start and pre-deploy commands). `railway config plan --file deploy/railway/railway.ts --environment production` shows a no-op while the file matches Railway; apply only a plan you have read.

## Deploy

1. **Back up**, when what you deploy adds a migration. A full `pg_dump` of production, kept off the repo (`docs/self-hosting.md`, Upgrading).
2. **Rehearse**, when it adds a migration. `bun run db:rehearse` from the checkout you deploy: "dry run passed".
3. **Check out what you deploy.** A clean checkout of main (or the release tag): `git status` prints nothing and `git rev-parse HEAD` is the commit you mean. `railway up` uploads the working tree, minus what `.gitignore` lists, so an uncommitted edit would ship.
4. **Deploy the api first**, from the repo root. Its pre-deploy (`python -m foodable_api.migrate`) migrates before the new code takes traffic, and the web and caddy wait on its `/readyz`:

    ```sh
    railway up --ci --service api --environment production -m "main $(git rev-parse --short HEAD)"
    ```

    - Check: the command ends with `Deploy complete`, and `curl -s -o /dev/null -w '%{http_code}\n' https://food.mrflow.dev/readyz` prints `200`.

5. **Then the web, then caddy**, the same command with `--service web` and `--service caddy`, checking `/readyz` after each. A deploy that only changes one image may skip the others, but a migration always goes through the api.

The upload is the repo root, which is the build context every Dockerfile copies from. Railway builds it with the service's own `dockerfilePath` setting (`deploy/Dockerfile.api`, `.web`, `.caddy`, declared in `railway.ts`), so `railway up` needs no Dockerfile flag and no `RAILWAY_DOCKERFILE_PATH` variable. A failed build or a failed pre-deploy or healthcheck leaves the running deployment serving: fix it and run the same command again.

## Rollback

1. **Code.** In Railway, open the service › Deployments, pick the last good deployment › ⋯ › Redeploy: the same image, with its pre-deploy. Or check out the last good commit cleanly and `railway up` it as above. Roll back in reverse order (caddy, web, api) when more than one changed.
2. **Schema.** Migrations do not roll back. They are expand, backfill, switch, contract, so the previous code runs on the newer schema; nothing is undone by hand.
3. **Data.** Only when household data was lost or damaged: restore step 1's dump. That is a production database action: the owner decides it, and takes a fresh dump of the current state first.

## What the cutover to three services taught

The move from the single `foodable` service to caddy, api and web (PR #362) left these, which still hold:

- `railway config` cannot stop a service (0 replicas is refused) and cannot register or move a custom domain. Domains are moved in the dashboard, and `railway.ts` declares none.
- Moving `food.mrflow.dev` to another service changed its DNS target: the Cloudflare CNAME had to point at the new one.
- Railway's edge reaches caddy from `100.64.0.0/10`. Caddy's `TRUSTED_PROXIES` must be `private_ranges 100.64.0.0/10` (space separated, never commas); without it every visitor is the edge's address and one person's failed sign-ins lock the whole household out.
- The old two-ledger-row rollback (delete the split's ledger rows, then redeploy the old service) is gone with the old service: rollback is the redeploy above.
- GitHub auto-deploys came with Railway's commit statuses and GitHub deployments on every commit, and Railway has no setting for one without the other, so the services were disconnected from the repository.
