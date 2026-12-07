// The Railway IaC file (deploy/railway/railway.ts) is the production deploy's
// shape: `railway config plan|apply --file deploy/railway/railway.ts`, in the
// order deploy/railway/cutover.md gives. Nothing here talks to Railway: the
// file is evaluated as the CLI evaluates it (the program's result through
// JSON.stringify, which is what the CLI reads back), in both of its stages,
// and the services it declares are compared with the images and the compose
// reference deploy they must match.
import { describe, expect, test } from "bun:test";
import { existsSync } from "node:fs";
import { join } from "node:path";
import {
    createRailwayContext,
    type ProjectDefinition,
    type RailwayProgram,
    type ServiceNode,
} from "railway/iac";
import program, {
    partial,
    programFor,
    STAGE,
    type Stage,
} from "../../deploy/railway/railway.ts";

const root = join(import.meta.dir, "../..");
const REGION = "us-east4-eqdc4a";
const HOUSEHOLD_REPO = "MrF1ow/foodable";

/** The GitHub repository a railway.ts deploys from (its `REPO`), or null. */
function declaredRepo(text: string): string | null {
    return /^const REPO = "([^"]+)";$/m.exec(text)?.[1] ?? null;
}

// A fork that deploys its own copy edits railway.ts as the foodable-setup
// skill says (its REPO and region, no old `foodable` service, STAGE live), so
// the household's stage and cutover pins below cannot hold there. They run
// wherever railway.ts still deploys the household's repo, and the household's
// own CI refuses to run without them.
const IAC_TEXT = await Bun.file(join(root, "deploy/railway/railway.ts")).text();
const HOUSEHOLD_IAC = declaredRepo(IAC_TEXT) === HOUSEHOLD_REPO;
const DOMAIN = { "food.mrflow.dev": { port: 8080 } };

/** The graph the CLI reads: the program's result as JSON. */
async function compile(
    p: RailwayProgram,
): Promise<ProjectDefinition & { variables?: unknown }> {
    const definition = await p(
        createRailwayContext({ command: "plan", environment: "production" }),
        (name, d) => ({ name, ...d }),
    );
    return JSON.parse(JSON.stringify(definition));
}

async function services(p: RailwayProgram): Promise<Map<string, ServiceNode>> {
    const out = new Map<string, ServiceNode>();
    for (const node of ((await compile(p)).resources ?? []).flat()) {
        if (node.type === "service") out.set(node.name, node as ServiceNode);
    }
    return out;
}

async function service(stage: Stage, name: string): Promise<ServiceNode> {
    const found = (await services(programFor(stage))).get(name);
    expect(found, `no service ${name}`).toBeDefined();
    return found!;
}

/** The compose reference deploy, which proves the same images work together. */
async function compose(): Promise<
    Record<
        string,
        { build?: { dockerfile?: string }; command?: string[]; image?: string }
    >
> {
    const doc = Bun.YAML.parse(
        await Bun.file(join(root, "deploy/compose.yml")).text(),
    ) as { services: Record<string, never> };
    return doc.services;
}

/** An image's CMD, as a command line. */
async function imageCommand(dockerfile: string): Promise<string> {
    const text = await Bun.file(join(root, dockerfile)).text();
    const cmd = text
        .split("\n")
        .map((l) => /^CMD\s+(\[.*\])$/.exec(l)?.[1])
        .find((c) => c !== undefined)!;
    return (JSON.parse(cmd) as string[]).join(" ");
}

const STAGES: Stage[] = [
    "prepare",
    "cutover",
    "live",
    "rollback-prepare",
    "rollback",
];
// The stages whose api pre-deploy migrates: not the two of the way back.
const RUNNING: Stage[] = ["prepare", "cutover", "live"];

/** The runbook's apply orders (cutover.md): each step is one apply. */
const FORWARD: Stage[] = ["prepare", "cutover", "live"];
const BACK_FROM_LIVE: Stage[] = [
    "live",
    "cutover",
    "rollback-prepare",
    "rollback",
];
const STOP_BEFORE_CUTOVER: Stage[] = ["prepare", "rollback"];
const RE_CUTOVER: Stage[] = ["rollback", "prepare", "cutover", "live"];
const ORDERS = [
    ["the cutover", FORWARD],
    ["the rollback from live", BACK_FROM_LIVE],
    ["the stop before the cutover", STOP_BEFORE_CUTOVER],
    ["the re-cutover", RE_CUTOVER],
] as const;

const OLD_LEDGER_VERSIONS = ["20261201100000", "20261201100100"];

async function runbook(): Promise<string> {
    return Bun.file(join(root, "deploy/railway/cutover.md")).text();
}

/** What one stage runs: the api's jobs, and whether the old service is up. */
async function runners(stage: Stage) {
    const all = await services(programFor(stage));
    const replicas = (name: string) =>
        all.get(name)!.deploy?.multiRegionConfig?.[REGION]?.numReplicas;
    return {
        apiJobs:
            replicas("api") !== 0 &&
            /FOODABLE_JOBS=on\b/.test(
                all.get("api")!.deploy?.startCommand ?? "",
            ),
        oldRunning: replicas("foodable") !== 0,
    };
}

/** Who holds the domain in one stage, and which services run there. */
async function serving(stage: Stage) {
    const all = await services(programFor(stage));
    const holders = [...all]
        .filter(([, n]) => n.networking?.customDomains)
        .map(([name]) => name);
    const running = [...all]
        .filter(
            ([, n]) => n.deploy?.multiRegionConfig?.[REGION]?.numReplicas !== 0,
        )
        .map(([name]) => name);
    return { holders, running };
}

describe("deploy/Caddyfile", () => {
    // The cutover waits on the client address caddy logs (cutover.md): the
    // edge's range is checked there before TRUSTED_PROXIES is trusted.
    test("logs each request with the peer and the visitor, cut to their network, and never the path or the headers", async () => {
        const text = await Bun.file(join(root, "deploy/Caddyfile")).text();
        const lines = text
            .split("\n")
            .map((l) => l.replace(/(^|\s)#.*$/, "").trim())
            .filter((l) => l !== "");
        // The site's own log block (the access log), not the global one.
        const site = lines.findIndex((l) => l.startsWith(":{$PORT"));
        expect(site).toBeGreaterThan(-1);
        const start = lines.indexOf("log {", site);
        expect(start).toBeGreaterThan(site);
        const block: string[] = [];
        let depth = 0;
        for (const line of lines.slice(start)) {
            if (line.endsWith("{")) depth++;
            if (line === "}") depth--;
            block.push(line);
            if (depth === 0) break;
        }
        expect(block).toContain("format filter {");
        for (const rule of [
            "request>uri delete",
            "request>headers delete",
            "resp_headers delete",
            "request>remote_ip ip_mask 24 48",
            "request>client_ip ip_mask 24 48",
        ]) {
            expect(block, rule).toContain(rule);
        }
        // Who may name the visitor stays a variable, set per deploy.
        expect(text).toContain("trusted_proxies static {$TRUSTED_PROXIES:}");
    });

    /** The lines of the Caddyfile's global options block, comments dropped. */
    async function globalBlock(): Promise<string[]> {
        const text = await Bun.file(join(root, "deploy/Caddyfile")).text();
        const lines = text
            .split("\n")
            .map((l) => l.replace(/(^|\s)#.*$/, "").trim())
            .filter((l) => l !== "");
        expect(lines[0]).toBe("{");
        const block: string[] = [];
        let depth = 0;
        for (const line of lines) {
            if (line.endsWith("{")) depth++;
            if (line === "}") depth--;
            block.push(line);
            if (depth === 0) break;
        }
        return block;
    }

    // Without strict mode Caddy takes X-Forwarded-For's leftmost entry,
    // which the visitor writes; strict reads it right to left and stops at the
    // first address no trusted proxy vouches for.
    test("reads X-Forwarded-For right to left, so a visitor's own leftmost entry is never the client", async () => {
        const block = await globalBlock();
        expect(block).toContain("trusted_proxies_strict");
        expect(block).toContain("client_ip_headers X-Real-IP X-Forwarded-For");
    });

    // A 502 is written by the error logger, which the site's access log
    // filter does not cover; the default logger gets the same filter.
    test("the default logger (where a failed upstream's error goes) drops the path and the headers and masks both addresses", async () => {
        const block = await globalBlock();
        const start = block.indexOf("log {");
        expect(start).toBeGreaterThan(-1);
        const log = block.slice(start);
        expect(log).toContain("format filter {");
        for (const rule of [
            "request>uri delete",
            "request>headers delete",
            "request>remote_ip ip_mask 24 48",
            "request>client_ip ip_mask 24 48",
        ]) {
            expect(log, rule).toContain(rule);
        }
    });

    test("says that caddy's /readyz falls through to the web's, the path the platform checks caddy on", async () => {
        const text = await Bun.file(join(root, "deploy/Caddyfile")).text();
        expect(text).not.toContain("No health path is routed");
        expect(text).toContain("/readyz");
    });
});

describe("deploy/compose.yml, the reference for the same images", () => {
    test("runs the caddy image the platform runs: built from deploy/Dockerfile.caddy, with no pin or mount of its own", async () => {
        const caddy = (await compose()).caddy as {
            build?: { context?: string; dockerfile?: string };
            image?: string;
            volumes?: string[];
        };
        expect(caddy.build).toEqual({
            context: "..",
            dockerfile: "deploy/Dockerfile.caddy",
        });
        expect(caddy.image).toBeUndefined();
        expect(caddy.volumes).toBeUndefined();
        // One caddy pin in the repo: the Dockerfile's.
        const pins = (await Bun.file(join(root, "deploy/compose.yml")).text())
            .split("\n")
            .filter((l) => /\bcaddy:\d/.test(l));
        expect(pins).toEqual([]);
    });

    test("says FOODABLE_FLAGS is the api's: the web never reads it", async () => {
        const text = await Bun.file(join(root, "deploy/compose.yml")).text();
        const note = text
            .split("\n")
            .filter((l) => /flag overrides/i.test(l))
            .join(" ");
        expect(note).toContain("read by the api");
        expect(note).not.toMatch(/both/);
        const reads: string[] = [];
        for (const file of new Bun.Glob("apps/web/src/**/*.ts").scanSync(
            root,
        )) {
            if (file.endsWith(".test.ts")) continue;
            const src = await Bun.file(join(root, file)).text();
            if (/env\.FOODABLE_FLAGS|env\[["']FOODABLE_FLAGS/.test(src)) {
                reads.push(file);
            }
        }
        expect(reads).toEqual([]);
    });
});

/** The names railway.ts's header tells the owner to set on one service. */
async function headerVariables(name: "api" | "web" | "caddy") {
    const lines = (
        await Bun.file(join(root, "deploy/railway/railway.ts")).text()
    ).split("\n");
    const start = lines.findIndex((l) => l.startsWith(`//   ${name} `));
    expect(start, name).toBeGreaterThan(-1);
    const block = [lines[start]!.slice(`//   ${name} `.length)];
    for (const l of lines.slice(start + 1)) {
        if (!/^\/\/ {9}/.test(l)) break;
        block.push(l);
    }
    // Every name on the lists has an underscore; prose ("URL") has none.
    return new Set(
        block.join(" ").match(/\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b/g) ?? [],
    );
}

/** The variables a service's own code reads (tests left out). */
async function reads(glob: string, pattern: RegExp): Promise<Set<string>> {
    const out = new Set<string>();
    for (const file of new Bun.Glob(glob).scanSync(root)) {
        if (/\.test\.ts$|test-support|\/tests\//.test(file)) continue;
        const src = await Bun.file(join(root, file)).text();
        for (const m of src.matchAll(pattern)) out.add(m[1]!);
    }
    return out;
}

// The header is the list step 3 copies from. A name the old service had
// and the new one reads must be on it (or the value is dropped at the
// cutover), and a secret goes only to a service that reads it.
describe("railway.ts's variable list", () => {
    // Read by the code, and deliberately not on the owner's list.
    const API_NOT_SET: Record<string, string> = {
        APP_ENV: "the image sets production",
        PORT: "the image sets it",
        FOODABLE_JOBS: "the start command of each stage sets it",
        FOODABLE_FLAGS:
            "the old service ignored it; step 3 says copy it only on purpose",
        TRUSTED_PROXY_CIDRS: "the private ranges by default, which caddy is in",
        TRUSTED_PROXY_HOPS: "unused with CLIENT_IP_SOURCE=x-real-ip",
    };
    const WEB_NOT_SET: Record<string, string> = {
        APP_ENV: "the image sets production",
        PORT: "the image sets it",
        NODE_ENV: "the runtime's",
        BUN_ENV: "the runtime's",
        TRUSTED_PROXY_HOPS: "unused with CLIENT_IP_SOURCE=x-real-ip",
        TRUST_CLOUDFLARE: "read only to refuse it",
        FOODABLE_PARITY_IDS: "parity recording only",
        FOODABLE_PARITY_NOW: "parity recording only",
        FOODABLE_PARITY_RUN: "parity recording only",
    };

    test("the api's list is every variable the api reads, less the ones the images and stages set", async () => {
        const read = await reads(
            "apps/api/foodable_api/core/config.py",
            /_(?:text|raw|list)\(env, "([A-Z][A-Z0-9_]+)"\)/g,
        );
        expect(read).toContain("FOODABLE_SIGNUP_POLICY");
        expect(read).toContain("ALLOWED_ORIGINS");
        const wanted = [...read].filter((n) => !(n in API_NOT_SET)).sort();
        expect([...(await headerVariables("api"))].sort()).toEqual(wanted);
    });

    test("the web's list is every variable the web reads, less the ones the images set, so it is handed no secret it never reads", async () => {
        const read = await reads(
            "apps/web/src/**/*.ts",
            /(?:process|Bun)\.env\.([A-Z][A-Z0-9_]+)/g,
        );
        expect(read).not.toContain("SESSION_SECRET");
        expect(read).not.toContain("OAUTH_CLIENT_SECRET");
        const wanted = [...read].filter((n) => !(n in WEB_NOT_SET)).sort();
        expect([...(await headerVariables("web"))].sort()).toEqual(wanted);
    });

    test("compose hands the web the same names as the header, and no secret it never reads", async () => {
        const web = (await compose()).web as unknown as {
            environment: Record<string, string>;
        };
        const names = Object.keys(web.environment)
            .filter((n) => n !== "APP_ENV" && n !== "PORT")
            .sort();
        expect(names).toEqual([...(await headerVariables("web"))].sort());
        for (const secret of [
            "SESSION_SECRET",
            "OAUTH_CLIENT_ID",
            "OAUTH_CLIENT_SECRET",
            "DATABASE_URL",
        ]) {
            expect(names).not.toContain(secret);
        }
    });

    test("cutover.md's step 3 compares foodable's variable names with each new service's, names only", async () => {
        const text = await runbook();
        const step3 = text.slice(
            text.indexOf("3. **Set the unmanaged variables**"),
            text.indexOf("4. **Give caddy"),
        );
        for (const name of ["FOODABLE_SIGNUP_POLICY", "ALLOWED_ORIGINS"]) {
            expect(step3, name).toContain(name);
        }
        expect(step3).toContain("for s in foodable api web caddy");
        expect(step3).toContain('railway variables --service "$s"');
        expect(step3).toContain("diff vars-foodable.txt vars-api.txt");
        expect(step3).toContain("diff vars-foodable.txt vars-web.txt");
        // Only the name of each line reaches the terminal, never a value.
        expect(step3).toContain("grep -oE '^[A-Z_][A-Z0-9_]*='");
    });
});

describe("whose deploy railway.ts declares", () => {
    test("reads the repo from its REPO line", () => {
        expect(declaredRepo(IAC_TEXT)).not.toBeNull();
        expect(
            declaredRepo('const X = 1;\nconst REPO = "someone/foodable";\n'),
        ).toBe("someone/foodable");
        expect(declaredRepo("const REPO = REPO_FROM_ENV;\n")).toBeNull();
    });

    test("a fork's copy, with its own REPO, skips the household's pins", () => {
        const fork = IAC_TEXT.replace(
            `const REPO = "${HOUSEHOLD_REPO}";`,
            'const REPO = "someone/foodable";',
        );
        expect(declaredRepo(fork)).toBe("someone/foodable");
        expect(declaredRepo(fork) === HOUSEHOLD_REPO).toBe(false);
    });

    test("in the household's own repo the pins always run: a changed REPO fails there instead of skipping them", () => {
        if (process.env.GITHUB_REPOSITORY === HOUSEHOLD_REPO) {
            expect(HOUSEHOLD_IAC).toBe(true);
        }
    });
});

describe.if(HOUSEHOLD_IAC)("deploy/railway/railway.ts", () => {
    test("is the foodable partial, so an apply touches only what it owns", () => {
        expect(partial).toBe("foodable");
    });

    test("is committed at the prepare stage, so applying it as it is in git never moves the domain", async () => {
        expect(STAGE).toBe("prepare");
        expect(await compile(program)).toEqual(
            await compile(programFor("prepare")),
        );
    });

    test.each(STAGES)(
        "%s declares caddy, api and web, and keeps the old foodable service",
        async (stage) => {
            expect(
                [...(await services(programFor(stage))).keys()].sort(),
            ).toEqual(["api", "caddy", "foodable", "web"]);
        },
    );

    test.each(STAGES)(
        "%s leaves every variable unmanaged: no service declares one",
        async (stage) => {
            expect((await compile(programFor(stage))).variables).toEqual({
                managed: false,
            });
            for (const [name, node] of await services(programFor(stage))) {
                expect(node.variables ?? {}, name).toEqual({});
            }
        },
    );

    test.each([
        ["api", "deploy/Dockerfile.api"],
        ["web", "deploy/Dockerfile.web"],
        ["caddy", "deploy/Dockerfile.caddy"],
    ])(
        "%s builds from %s in this repo's main branch, after CI",
        async (name, dockerfile) => {
            for (const stage of STAGES) {
                const node = await service(stage, name);
                expect(node.build?.builder).toBe("DOCKERFILE");
                expect(node.build?.dockerfilePath).toBe(dockerfile);
                expect(existsSync(join(root, dockerfile)), dockerfile).toBe(
                    true,
                );
                expect(node.source).toEqual({
                    type: "github",
                    repo: "MrF1ow/foodable",
                    branch: "main",
                    checkSuites: true,
                });
                expect(node.deploy?.multiRegionConfig).toEqual({
                    [REGION]: { numReplicas: stage === "rollback" ? 0 : 1 },
                });
                expect(node.deploy?.restartPolicyType).toBe("ON_FAILURE");
            }
        },
    );

    test("the api runs migrate as its pre-deploy, the command compose's migrate step runs", async () => {
        const migrate = (await compose()).migrate!;
        expect(migrate.build?.dockerfile).toBe("deploy/Dockerfile.api");
        for (const stage of RUNNING) {
            const node = await service(stage, "api");
            expect(node.deploy?.preDeployCommand).toEqual([
                migrate.command!.join(" "),
            ]);
            expect(node.deploy?.preDeployCommand).toEqual([
                "python -m foodable_api.migrate",
            ]);
        }
    });

    test("caddy, the web and the api go live only when ready: caddy and the web wait on the api's /readyz", async () => {
        for (const stage of STAGES) {
            for (const name of ["api", "web", "caddy"]) {
                const node = await service(stage, name);
                expect(node.deploy?.healthcheckPath, name).toBe("/readyz");
                expect(node.deploy?.healthcheckTimeout).toBeGreaterThan(0);
            }
            // Only the api migrates.
            for (const name of ["caddy", "web"]) {
                expect(
                    (await service(stage, name)).deploy?.preDeployCommand,
                ).toBe(undefined);
            }
        }
    });

    test("the api runs its image's command, with the jobs off until the cutover and on after it", async () => {
        const cmd = await imageCommand("deploy/Dockerfile.api");
        expect(cmd).toBe("python -m foodable_api.serve");
        for (const stage of [
            "prepare",
            "cutover",
            "rollback-prepare",
            "rollback",
        ] as const) {
            expect(
                (await service(stage, "api")).deploy?.startCommand,
                stage,
            ).toBe(`env FOODABLE_JOBS=off ${cmd}`);
        }
        expect((await service("live", "api")).deploy?.startCommand).toBe(
            `env FOODABLE_JOBS=on ${cmd}`,
        );
        // Only the api's command is set: the others run their image's own.
        for (const stage of STAGES) {
            for (const name of ["caddy", "web", "foodable"]) {
                expect(
                    (await service(stage, name)).deploy?.startCommand,
                ).toBeUndefined();
            }
        }
    });

    test("at prepare the domain stays on the old service, which keeps serving", async () => {
        const all = await services(programFor("prepare"));
        const holders = [...all]
            .filter(([, n]) => n.networking?.customDomains)
            .map(([name, n]) => [name, n.networking!.customDomains]);
        expect(holders).toEqual([["foodable", DOMAIN]]);
        expect(all.get("foodable")!.deploy?.multiRegionConfig).toEqual({
            [REGION]: { numReplicas: 1 },
        });
    });

    test.each(["cutover", "live"] as const)(
        "at %s the domain is caddy's and the old service is stopped at zero replicas, not deleted",
        async (stage) => {
            const all = await services(programFor(stage));
            const holders = [...all]
                .filter(([, n]) => n.networking?.customDomains)
                .map(([name, n]) => [name, n.networking!.customDomains]);
            expect(holders).toEqual([["caddy", DOMAIN]]);
            // Zero survives into the graph (the SDK drops null, not 0).
            expect(all.get("foodable")!.deploy?.multiRegionConfig).toEqual({
                [REGION]: { numReplicas: 0 },
            });
        },
    );

    // The old service's jobs take no advisory lock, so the api's must
    // never run while it does. The apply that stops the old service leaves the
    // jobs off; only the next one, once the runbook has seen the old
    // deployment gone, turns them on. Going back runs the other way.
    test.each(STAGES)(
        "%s never declares the api's jobs on while the old service runs",
        async (stage) => {
            const r = await runners(stage);
            expect(r.apiJobs && r.oldRunning).toBe(false);
        },
    );

    test.each(ORDERS)(
        "%s: no one apply both moves the api's jobs and the old service",
        async (_name, order) => {
            for (let i = 1; i < order.length; i++) {
                const a = await runners(order[i - 1]!);
                const b = await runners(order[i]!);
                const moved = [
                    a.apiJobs !== b.apiJobs ? "jobs" : null,
                    a.oldRunning !== b.oldRunning ? "old service" : null,
                ].filter(Boolean);
                expect(
                    moved.length,
                    `${order[i - 1]} -> ${order[i]}: ${moved.join(", ")}`,
                ).toBeLessThanOrEqual(1);
            }
            // The jobs come on last going forward, and go off first going back.
            expect((await runners("live")).apiJobs).toBe(true);
            expect((await runners("cutover")).apiJobs).toBe(false);
        },
    );

    // In the rollback nothing of the new stack may run the api's
    // migrate, or it writes back the ledger rows the old service's pre-deploy
    // refuses. A push to main still deploys the api (its source is main), so
    // the pre-deploy itself is a no-op there: an absent preDeploy is dropped
    // by the SDK and would leave Railway's migrate in place.
    test("rollback: caddy, api and web at zero replicas, the api's pre-deploy a no-op, the old service back on the domain", async () => {
        const all = await services(programFor("rollback"));
        for (const name of ["caddy", "api", "web"]) {
            expect(all.get(name)!.deploy?.multiRegionConfig, name).toEqual({
                [REGION]: { numReplicas: 0 },
            });
            expect(all.get(name)!.networking?.customDomains, name).toBe(
                undefined,
            );
        }
        const preDeploy = all.get("api")!.deploy?.preDeployCommand;
        expect(preDeploy).toEqual(["echo rollback stage: migrate skipped"]);
        expect(preDeploy!.join(" ")).not.toContain("foodable_api");
        const old = all.get("foodable")!;
        expect(old.deploy?.multiRegionConfig).toEqual({
            [REGION]: { numReplicas: 1 },
        });
        expect(old.networking?.customDomains).toEqual(DOMAIN);
        expect(old.deploy?.preDeployCommand).toEqual(["bun run db:migrate"]);
    });

    // The way back must not take the household offline while the ledger
    // rows are deleted and the old service redeploys. The domain only ever
    // moves to a service that already ran in the stage before, and every
    // stage has a running service holding it.
    test.each(ORDERS)(
        "%s: the domain is always held by a running service, and moves only to one already running",
        async (_name, order) => {
            for (const stage of order) {
                const s = await serving(stage);
                expect(s.holders.length, stage).toBe(1);
                expect(s.running, stage).toContain(s.holders[0]!);
            }
            for (let i = 1; i < order.length; i++) {
                const a = await serving(order[i - 1]!);
                const b = await serving(order[i]!);
                if (a.holders[0] === b.holders[0]) continue;
                expect(
                    a.running,
                    `${order[i - 1]} -> ${order[i]}: ${b.holders[0]} was not running`,
                ).toContain(b.holders[0]!);
            }
        },
    );

    test("rollback-prepare: the new stack keeps serving with the domain while the api's pre-deploy is a no-op, and the old service comes back without it", async () => {
        const all = await services(programFor("rollback-prepare"));
        for (const name of ["caddy", "api", "web", "foodable"]) {
            expect(all.get(name)!.deploy?.multiRegionConfig, name).toEqual({
                [REGION]: { numReplicas: 1 },
            });
        }
        expect(all.get("caddy")!.networking?.customDomains).toEqual(DOMAIN);
        expect(all.get("foodable")!.networking?.customDomains).toBe(undefined);
        expect(all.get("api")!.deploy?.preDeployCommand).toEqual([
            "echo rollback stage: migrate skipped",
        ]);
        expect(all.get("api")!.deploy?.startCommand).toContain(
            "FOODABLE_JOBS=off",
        );
    });

    test("no config-as-code file in the repo could put migrate back on a deploy from main", () => {
        const found = [
            ...new Bun.Glob("**/railway.{json,toml}").scanSync({
                cwd: root,
                dot: true,
            }),
        ].filter((f) => !f.includes("node_modules"));
        expect(found).toEqual([]);
    });

    test("cutover.md's rollback turns the jobs off, makes migrate a no-op, deletes the ledger rows, redeploys the old service, and only then moves the domain back", async () => {
        const text = await runbook();
        const rollback = text.slice(text.indexOf("## Rollback"));
        const jobsOff = rollback.indexOf('STAGE = "cutover"');
        const noop = rollback.indexOf('STAGE = "rollback-prepare"');
        const del = rollback.indexOf("delete from foodable_migrations");
        const redeploy = rollback.indexOf("Redeploy");
        const domainBack = rollback.indexOf('STAGE = "rollback"', redeploy);
        expect(jobsOff).toBeGreaterThan(-1);
        expect(noop).toBeGreaterThan(jobsOff);
        expect(del).toBeGreaterThan(noop);
        expect(redeploy).toBeGreaterThan(del);
        expect(domainBack).toBeGreaterThan(redeploy);
        // Step 10's stop takes the same road.
        const stop = text.slice(
            text.indexOf("10. **Snapshot after**"),
            text.indexOf("## Cutover"),
        );
        expect(stop).toContain("Rollback");
    });

    test("cutover.md's stage table names the five stages in the order the file declares them", async () => {
        const text = await runbook();
        const header = text
            .split("\n")
            .find((l) => l.startsWith("|") && l.includes('STAGE = "prepare"'))!;
        expect(header).toBeDefined();
        const named = [...header.matchAll(/STAGE = "([\w-]+)"/g)].map(
            (m) => m[1],
        );
        expect(named).toEqual(STAGES);
    });

    test.each(STAGES)(
        "%s keeps the old foodable service as it was for rollback",
        async (stage) => {
            const node = await service(stage, "foodable");
            // Its last image's pre-deploy is the Bun runner from that image; the
            // rollback (cutover.md) redeploys that image with it, unchanged.
            expect(node.deploy?.preDeployCommand).toEqual([
                "bun run db:migrate",
            ]);
            expect(node.deploy?.healthcheckPath).toBe("/health");
            expect(node.build?.dockerfilePath).toBe("Dockerfile");
        },
    );

    test("the graph sends no deployment trigger branch for the old service: there is no field for 'off', so cutover.md turns it off by hand", async () => {
        for (const stage of STAGES) {
            // railway@3.17.0 drops a null branch before the graph: the source
            // the CLI reads has no branch at all, and no other field of the
            // SDK means "no trigger". The test pins the graph, not the input.
            expect((await service(stage, "foodable")).source).toEqual({
                type: "github",
                repo: "MrF1ow/foodable",
                checkSuites: true,
            });
        }
        const runbook = await Bun.file(
            join(root, "deploy/railway/cutover.md"),
        ).text();
        expect(runbook).toContain("Disable");
        expect(runbook).toMatch(/automatic deployments/i);
    });

    test("cutover.md says db:rehearse fails while rolled back, and why", async () => {
        const runbook = await Bun.file(
            join(root, "deploy/railway/cutover.md"),
        ).text();
        const rollback = runbook.slice(runbook.indexOf("## Rollback"));
        expect(rollback).toContain("`bun run db:rehearse` fails");
        expect(rollback).toContain(
            'relation "public.feature_flag_values" does not exist',
        );
        // The two ledger rows the rollback deletes are the two new migrations.
        for (const version of OLD_LEDGER_VERSIONS) {
            expect(rollback).toContain(`'${version}'`);
            expect(
                [
                    ...new Bun.Glob(`${version}_*.sql`).scanSync(
                        join(root, "db/migrations"),
                    ),
                ].length,
                version,
            ).toBe(1);
        }
    });

    test("cutover.md names both stages and the checks the cutover waits on", async () => {
        const runbook = await Bun.file(
            join(root, "deploy/railway/cutover.md"),
        ).text();
        for (const needed of [
            'STAGE = "prepare"',
            'STAGE = "cutover"',
            'STAGE = "live"',
            'STAGE = "rollback-prepare"',
            'STAGE = "rollback"',
            "db:check-data",
            "/readyz",
            "2025-11-25",
            "2026-07-28",
            "TRUSTED_PROXIES",
            "client_ip",
            "Rollback",
        ]) {
            expect(runbook, needed).toContain(needed);
        }
    });

    // Food.mrflow.dev is behind Cloudflare's proxy, so caddy's
    // client_ip there is a Cloudflare address; the visitor shows in the api's
    // rate-limit key, through CF-Connecting-IP and the origin secret.
    test("cutover.md checks the visitor's address behind Cloudflare in the api's rate-limit key, not in caddy's log", async () => {
        const text = await runbook();
        const step13 = text.slice(
            text.indexOf("Check the new stack on the real domain"),
            text.indexOf("## Rollback"),
        );
        expect(step13).toContain("Cloudflare");
        expect(step13).toContain("rate_limit_buckets");
        expect(step13).toContain("CF-Connecting-IP");
    });

    /** One numbered step of the runbook, up to the next one. */
    async function step(n: number, next: string): Promise<string> {
        const text = await runbook();
        const start = text.indexOf(`\n${n}. **`);
        expect(start, `step ${n}`).toBeGreaterThan(-1);
        return text.slice(start, text.indexOf(next, start));
    }

    // PUBLIC_ORIGIN names the real domain, so step 9's sign-in on
    // caddy's generated domain lands on the old service; the page checks must
    // run back on $G.
    test("cutover.md's step 9 sends the owner back to the generated domain after sign-in, before any page check", async () => {
        const step9 = await step(9, "\n10. **");
        const signIn = step9.indexOf("Sign in at `https://$G/login`");
        const back = step9.indexOf("Go back to `https://$G/`");
        const pages = step9.indexOf(
            "open Today, Kitchen, Recipes and Settings",
        );
        expect(signIn).toBeGreaterThan(-1);
        expect(step9).toContain("`PUBLIC_ORIGIN` names it");
        expect(back).toBeGreaterThan(signIn);
        expect(pages).toBeGreaterThan(back);
        expect(step9).toContain("address bar");
    });

    async function writersStopped(): Promise<string> {
        const text = await runbook();
        return text.slice(
            text.indexOf("## Writers stopped"),
            text.indexOf("## Prepare"),
        );
    }

    // In schedules mode the old restock runner is due every day once
    // local time passes restock.time, and each run stamps households.
    test("cutover.md's step 7 starts only once today's restock has run, or restock is off", async () => {
        const step7 = await step(7, "\n8. **");
        const restock = step7.indexOf("`restock_last_run_on` = today");
        expect(restock).toBeGreaterThan(-1);
        expect(restock).toBeLessThan(step7.indexOf("B64="));
        expect(step7).toContain("`restock_enabled` false");
        expect(await writersStopped()).toContain("on **any** day");
    });

    // A sign-in on a legacy bcrypt hash rewrites users.password_hash,
    // which stays in the check.
    test("cutover.md's step 7 starts only once no password is a legacy bcrypt hash", async () => {
        const step7 = await step(7, "\n8. **");
        const bcrypt = step7.indexOf(
            "select count(*) from users where password_hash like '$2%';",
        );
        expect(bcrypt).toBeGreaterThan(-1);
        expect(bcrypt).toBeLessThan(step7.indexOf("B64="));
        expect(await writersStopped()).toContain("`users.password_hash`");
    });

    // While rolled back the two ledger rows are gone and db:rehearse
    // fails, so the re-cutover puts them back (the apply of prepare) before
    // the rehearsal.
    test("cutover.md's re-cutover applies prepare before it rehearses, so every step can pass", async () => {
        const text = await runbook();
        const re = text.slice(text.indexOf("7. **Re-cutover**"));
        const prepare = re.indexOf('apply `STAGE = "prepare"`');
        const rehearse = re.indexOf("`bun run db:rehearse`");
        const snapshot = re.indexOf("Step 7: snapshot before");
        expect(snapshot).toBeGreaterThan(-1);
        expect(prepare).toBeGreaterThan(snapshot);
        expect(rehearse).toBeGreaterThan(prepare);
        expect(re).toContain("`nothing pending`");
    });

    // The 2026-07-28 era refuses a request without its _meta (HTTP 400): the
    // runbook gives the body the api's own test client sends.
    test("cutover.md gives the /mcp 2026-07-28 request with the headers and params._meta that era needs", async () => {
        const text = await runbook();
        for (const needed of [
            "mcp-protocol-version: 2026-07-28",
            "mcp-method: tools/list",
            '"io.modelcontextprotocol/protocolVersion": "2026-07-28"',
            '"io.modelcontextprotocol/clientCapabilities": {}',
        ]) {
            expect(text, needed).toContain(needed);
        }
    });
});
