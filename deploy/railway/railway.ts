// Railway infrastructure as code for the household's deploy.
// Editing or pushing this file changes nothing on Railway: from the repo root,
// `railway config plan --file deploy/railway/railway.ts --environment production`
// previews the difference and `railway config apply` with the same arguments is
// what applies it. scripts/conventions/railway-iac.test.ts pins its shape, and
// deploy/railway/cutover.md is the deploy and rollback runbook.
//
// Three services run the repo's images: caddy (deploy/Dockerfile.caddy, the one
// public origin), the api (deploy/Dockerfile.api: /api/v1, /mcp, sign-in, the
// background jobs, and the migrations as its pre-deploy) and the web
// (deploy/Dockerfile.web: the household pages). Each builds from the repo root,
// the build context every Dockerfile copies from, with the Dockerfile named by
// `dockerfilePath`.
//
// No service declares a source, and none is connected to GitHub, so a merge to
// main deploys nothing. Production deploys by hand from a clean checkout of
// main, with `railway up` per service (cutover.md); the upload builds with the
// service's `dockerfilePath` below. Declaring `empty()` would change the live
// source type, and leaving `restartPolicyType` out keeps Railway's default
// (restart on failure): as written, the plan is a no-op.
//
// The custom domain (food.mrflow.dev, on caddy) is not declared: Railway's
// config refuses to register a custom domain, so it is kept as Railway holds it.
//
// Variables are unmanaged: no value, secret or not, is read or written here.
// Non-secret defaults (APP_ENV, PORT) are in the Dockerfiles. Set these on the
// services in Railway (see deploy/compose.yml for what each one means). Each
// list is every name that service reads (scripts/conventions/railway-iac.test.ts
// checks it), so a secret goes only where it is read:
//
//   api    DATABASE_URL (the Postgres service's private URL), DATABASE_APP_URL,
//          OAUTH_CLIENT_ID, OAUTH_CLIENT_SECRET, SESSION_SECRET, PUBLIC_ORIGIN,
//          ALLOWED_REDIRECT_URIS, OFF_USER_AGENT, OFF_REGION (us, europe or
//          all; unset means us), CLIENT_IP_SOURCE=x-real-ip,
//          FOODABLE_SIGNUP_POLICY (optional), ALLOWED_ORIGINS (optional),
//          CLOUDFLARE_ORIGIN_SECRET (when Cloudflare fronts the domain)
//   web    API_URL=http://api.railway.internal:8080, PUBLIC_ORIGIN,
//          CLIENT_IP_SOURCE=x-real-ip, ALLOWED_ORIGINS (optional, as on the
//          api), CLOUDFLARE_ORIGIN_SECRET (as on the api)
//   caddy  API_UPSTREAM=api.railway.internal:8080,
//          WEB_UPSTREAM=web.railway.internal:8080, TRUSTED_PROXIES (the
//          ranges Railway's edge reaches caddy from: on Railway
//          "private_ranges 100.64.0.0/10", space separated, never commas;
//          unset, every visitor would be the edge)
//
// The api and the web refuse to boot without CLIENT_IP_SOURCE (APP_ENV is
// production in both images). The api and the web have no public domain: only
// caddy, on the private network, reaches them, so the X-Real-IP they trust is
// always the one caddy set.
import {
    defineRailway,
    project,
    service,
    type RailwayProgram,
} from "railway/iac";

// This repository manages only its own resources in the environment. Other
// repositories export their own partial name, and an apply deletes only what
// this partial owns and no longer declares.
// See https://docs.railway.com/infrastructure-as-code#multi-repo-projects
export const partial = "foodable";

/** Where every service runs. A fork that deploys its own copy sets its own. */
export const REGION = "us-east4-eqdc4a";

/**
 * A service that builds one of the repo's Dockerfiles from an upload of the
 * repo root, at one replica.
 */
function fromDockerfile(dockerfilePath: string) {
    return {
        build: {
            buildEnvironment: "V3",
            builder: "DOCKERFILE",
            dockerfilePath,
        },
        replicas: { [REGION]: 1 },
    } as const;
}

export const program: RailwayProgram = defineRailway(() => {
    const caddy = service("caddy", {
        ...fromDockerfile("deploy/Dockerfile.caddy"),
        // Through caddy to the web's /readyz, which asks the api's: caddy
        // goes live only once the whole chain answers. Caddy itself serves
        // no health path (deploy/Caddyfile).
        healthcheck: "/readyz",
        healthcheckTimeout: 300,
    });

    const api = service("api", {
        ...fromDockerfile("deploy/Dockerfile.api"),
        // The Python runner, with its advisory lock: the same command as
        // deploy/compose.yml's migrate step.
        preDeploy: "python -m foodable_api.migrate",
        // The image's own command with the background jobs on
        // (FOODABLE_JOBS, apps/api/foodable_api/core/config.py).
        start: "env FOODABLE_JOBS=on python -m foodable_api.serve",
        // 200 once both pools answer and every migration file is applied.
        healthcheck: "/readyz",
        healthcheckTimeout: 120,
    });

    const web = service("web", {
        ...fromDockerfile("deploy/Dockerfile.web"),
        // 200 once the api's /readyz answers; /health is the web alone.
        healthcheck: "/readyz",
        healthcheckTimeout: 120,
    });

    return project("foodable", {
        // Read by the Railway CLI; the SDK's types do not declare it yet.
        // Without it the CLI refuses to plan while Railway holds variables
        // this file does not declare.
        // @ts-expect-error -- read by the Railway CLI; railway@3.17.0's types lack it
        variables: { managed: false },
        resources: [caddy, api, web],
    });
});

export default program;
