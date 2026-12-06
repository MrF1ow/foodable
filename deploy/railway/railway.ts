// Railway infrastructure as code for the household's deploy (I15, Q10, Q14).
// Editing or pushing this file changes nothing on Railway: from the repo root,
// `railway config plan --file deploy/railway/railway.ts` previews the
// difference and `railway config apply --file deploy/railway/railway.ts` is what
// applies it. scripts/conventions/railway-iac.test.ts pins its shape, and
// deploy/railway/cutover.md is the order to apply it in.
//
// Three services run the repo's images: caddy (deploy/Dockerfile.caddy, the one
// public origin), the api (deploy/Dockerfile.api: /api/v1, /mcp, sign-in, the
// jobs, and the migrations as its pre-deploy) and the web (deploy/Dockerfile.web:
// the household pages). Each builds from the repo root, the build context every
// Dockerfile copies from, with the Dockerfile named by `dockerfilePath`. The old
// `foodable` service (the Bun server before the split) stays declared, so an
// apply never deletes it, and it is the rollback (Q25).
//
// STAGE (below) picks one of five shapes. cutover.md applies them in order,
// one apply per step, and never with one apply that both starts the api's jobs
// and stops the old service (the old jobs take no lock, so the two runners must
// not overlap), nor with one that gives the domain to a service not already
// running:
//
//   prepare   caddy, the api and the web exist and deploy from main, with no
//             custom domain and the api's background jobs off (the old service
//             still runs its own). food.mrflow.dev stays on the old service,
//             which keeps serving. This is the committed value: applying the
//             file as it is in git never moves the domain.
//   cutover   the domain on caddy and the old service at zero replicas:
//             stopped, its settings, variables and deployments kept. The api's
//             jobs are still off.
//   live      the same, with the api's jobs on: applied only once the runbook
//             has seen the old service's deployment gone.
//   rollback-prepare
//             the first step back from cutover (jobs already off): caddy, the
//             api and the web keep serving at one replica with caddy holding
//             the domain, the api's pre-deploy becomes a no-op, and the old
//             service comes back to one replica without the domain. Its
//             deployment refuses to start until the two new ledger rows are
//             deleted; the runbook deletes them here and redeploys it, so the
//             household keeps the new stack until the old one is healthy.
//   rollback  back to the old service (Q25): the domain on the old service at
//             one replica; caddy, the api and the web at zero replicas, with
//             the api's pre-deploy still a no-op, so nothing of the new stack
//             migrates while it holds, a push to main included (a migrate
//             after the delete would write the rows back, and the old
//             service's pre-deploy refuses a version it has no file for).
//             Applied from rollback-prepare once the old service is healthy
//             again, or from prepare before the cutover (the old service still
//             holds the domain), and then before the rows are deleted.
//
// Variables are unmanaged: no value, secret or not, is read or written here.
// Non-secret defaults (APP_ENV, PORT) are in the Dockerfiles. Set these on the
// services in Railway (see deploy/compose.yml for what each one means); the
// optional ones only when the old service has them. Each list is every name
// that service reads (scripts/conventions/railway-iac.test.ts checks it), so
// a secret goes only where it is read:
//
//   api    DATABASE_URL (the Postgres service's private URL), DATABASE_APP_URL,
//          OAUTH_CLIENT_ID, OAUTH_CLIENT_SECRET, SESSION_SECRET, PUBLIC_ORIGIN,
//          ALLOWED_REDIRECT_URIS, OFF_USER_AGENT, CLIENT_IP_SOURCE=x-real-ip,
//          FOODABLE_SIGNUP_POLICY (optional), ALLOWED_ORIGINS (optional),
//          CLOUDFLARE_ORIGIN_SECRET (when Cloudflare fronts the domain)
//   web    API_URL=http://api.railway.internal:8080, PUBLIC_ORIGIN,
//          CLIENT_IP_SOURCE=x-real-ip, ALLOWED_ORIGINS (optional, as on the
//          api), CLOUDFLARE_ORIGIN_SECRET (as on the api)
//   caddy  API_UPSTREAM=api.railway.internal:8080,
//          WEB_UPSTREAM=web.railway.internal:8080, TRUSTED_PROXIES (the
//          range Railway's edge reaches caddy from: private_ranges is the
//          starting value, to be checked against the address caddy logs;
//          several ranges are space separated, never commas,
//          before the cutover; unset, every visitor would be the edge)
//
// The api and the web refuse to boot without CLIENT_IP_SOURCE (APP_ENV is
// production in both images). The api and the web have no public domain: only
// caddy, on the private network, reaches them, so the X-Real-IP they trust is
// always the one caddy set.
import {
    defineRailway,
    github,
    project,
    service,
    type RailwayProgram,
} from "railway/iac";

// This repository manages only its own resources in the environment. Other
// repositories export their own partial name, and an apply deletes only what
// this partial owns and no longer declares: every service it owned before
// (foodable) stays declared below.
// See https://docs.railway.com/infrastructure-as-code#multi-repo-projects
export const partial = "foodable";

export type Stage =
    "prepare" | "cutover" | "live" | "rollback-prepare" | "rollback";

/**
 * The stage an apply of this file declares. Committed as "prepare"; cutover.md
 * says when to change it, and to commit the change once it is applied.
 */
export const STAGE: Stage = "prepare";

const REPO = "MrF1ow/foodable";
const REGION = "us-east4-eqdc4a";
const DOMAIN = { domain: "food.mrflow.dev", port: 8080 };

// The api image's own command, with its background jobs switched on or off
// (FOODABLE_JOBS, apps/api/foodable_api/core/config.py). Every stage names it,
// so none leaves the start command to whatever Railway held before.
const JOBS_OFF = "env FOODABLE_JOBS=off python -m foodable_api.serve";
const API_START = {
    prepare: JOBS_OFF,
    cutover: JOBS_OFF,
    live: "env FOODABLE_JOBS=on python -m foodable_api.serve",
    "rollback-prepare": JOBS_OFF,
    rollback: JOBS_OFF,
} as const satisfies Record<Stage, string>;

// The api's pre-deploy. The Python runner, with its advisory lock, from the api
// image (Q14): the same command as deploy/compose.yml's migrate step. On the way
// back (rollback-prepare, rollback) it is a command that does nothing: leaving the field out would not
// clear it (the SDK drops an absent preDeploy, and Railway keeps the last one).
const NO_MIGRATE = "echo rollback stage: migrate skipped";
const API_PRE_DEPLOY = {
    prepare: "python -m foodable_api.migrate",
    cutover: "python -m foodable_api.migrate",
    live: "python -m foodable_api.migrate",
    "rollback-prepare": NO_MIGRATE,
    rollback: NO_MIGRATE,
} as const satisfies Record<Stage, string>;

// Who holds food.mrflow.dev, and whether the old service runs, per stage.
const DOMAIN_ON = {
    prepare: "foodable",
    cutover: "caddy",
    live: "caddy",
    "rollback-prepare": "caddy",
    rollback: "foodable",
} as const satisfies Record<Stage, "caddy" | "foodable">;
const OLD_RUNS = {
    prepare: true,
    cutover: false,
    live: false,
    "rollback-prepare": true,
    rollback: true,
} as const satisfies Record<Stage, boolean>;

/**
 * A service that builds one of the repo's Dockerfiles from main, after CI, at
 * one replica, or at none once rolled back.
 */
function fromDockerfile(dockerfilePath: string, stage: Stage) {
    return {
        source: github(REPO, { branch: "main", checkSuites: true }),
        build: {
            buildEnvironment: "V3",
            builder: "DOCKERFILE",
            dockerfilePath,
        },
        replicas: { [REGION]: stage === "rollback" ? 0 : 1 },
        deploy: { restartPolicyType: "ON_FAILURE" },
    } as const;
}

/** The project as one stage declares it. */
export function programFor(stage: Stage): RailwayProgram {
    const domainOn = DOMAIN_ON[stage];
    return defineRailway(() => {
        const caddy = service("caddy", {
            ...fromDockerfile("deploy/Dockerfile.caddy", stage),
            // Through caddy to the web's /readyz, which asks the api's: caddy
            // goes live only once the whole chain answers. Caddy itself serves
            // no health path (deploy/Caddyfile).
            healthcheck: "/readyz",
            healthcheckTimeout: 300,
            ...(domainOn === "caddy" ? { domains: [DOMAIN] } : {}),
        });

        const api = service("api", {
            ...fromDockerfile("deploy/Dockerfile.api", stage),
            preDeploy: API_PRE_DEPLOY[stage],
            start: API_START[stage],
            // 200 once both pools answer and every migration file is applied (I17).
            healthcheck: "/readyz",
            healthcheckTimeout: 120,
        });

        const web = service("web", {
            ...fromDockerfile("deploy/Dockerfile.web", stage),
            // 200 once the api's /readyz answers; /health is the web alone.
            healthcheck: "/readyz",
            healthcheckTimeout: 120,
        });

        // The service that ran the whole app before the split (the Bun server
        // from the root Dockerfile, which is gone from main). It keeps the
        // domain and serves until the cutover, then stops at zero replicas with
        // its last deployment kept for rollback (Q25): rollback-prepare gives
        // it back one replica, and rollback the domain. Its deployment trigger is
        // turned off by hand (cutover.md): railway@3.17.0 has no field for "no
        // trigger" (a null branch is dropped before the graph), so the source
        // declares none and the trigger is left as Railway holds it.
        const foodable = service("foodable", {
            source: github(REPO, { branch: null, checkSuites: true }),
            build: {
                buildEnvironment: "V3",
                builder: "DOCKERFILE",
                dockerfilePath: "Dockerfile",
            },
            healthcheck: "/health",
            healthcheckTimeout: 60,
            preDeploy: "bun run db:migrate",
            replicas: { [REGION]: OLD_RUNS[stage] ? 1 : 0 },
            deploy: { restartPolicyType: "ON_FAILURE" },
            ...(domainOn === "foodable" ? { domains: [DOMAIN] } : {}),
        });

        return project("foodable", {
            // Read by the Railway CLI; the SDK's types do not declare it yet.
            // Without it the CLI refuses to plan while Railway holds variables
            // this file does not declare.
            // @ts-expect-error -- read by the Railway CLI; railway@3.17.0's types lack it
            variables: { managed: false },
            resources: [caddy, api, web, foodable],
        });
    });
}

export default programFor(STAGE);
