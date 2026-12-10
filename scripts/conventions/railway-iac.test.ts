// The Railway IaC file (deploy/railway/railway.ts) is the production deploy's
// settings: `railway config plan --file deploy/railway/railway.ts` shows a
// no-op while it matches Railway, and deploy/railway/cutover.md is how
// production is deployed by hand. Nothing here talks to Railway: the file is
// evaluated as the CLI evaluates it (the program's result through
// JSON.stringify, which is what the CLI reads back), and the services it
// declares are compared with the images and the compose reference deploy they
// must match.
import { describe, expect, test } from "bun:test";
import { existsSync } from "node:fs";
import { join } from "node:path";
import {
    createRailwayContext,
    type ProjectDefinition,
    type RailwayProgram,
    type ServiceNode,
} from "railway/iac";
import program, { partial, REGION } from "../../deploy/railway/railway.ts";

const root = join(import.meta.dir, "../..");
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

describe("deploy/Caddyfile", () => {
    // The visitor's address is checked in the address caddy logs: the edge's
    // range is trusted only through TRUSTED_PROXIES (cutover.md).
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
    test("runs the caddy image the platform runs: built from deploy/Dockerfile.caddy or its published image, with no pin or mount of its own", async () => {
        const caddy = (await compose()).caddy as {
            build?: { context?: string; dockerfile?: string };
            image?: string;
            volumes?: string[];
        };
        expect(caddy.build).toEqual({
            context: "..",
            dockerfile: "deploy/Dockerfile.caddy",
        });
        // The only image named is the one the release publishes from that
        // same Dockerfile (.github/workflows/publish-images.yml).
        expect(caddy.image).toBe(
            "ghcr.io/mrf1ow/foodable-caddy:${FOODABLE_VERSION:-latest}",
        );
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

// The header is the list the owner sets variables from: every name a
// service reads is on it, and a secret goes only to a service that reads it.
describe("railway.ts's variable list", () => {
    // Read by the code, and deliberately not on the owner's list.
    const API_NOT_SET: Record<string, string> = {
        APP_ENV: "the image sets production",
        PORT: "the image sets it",
        FOODABLE_JOBS: "the api's start command sets it",
        FOODABLE_FLAGS: "overrides the owner's switches: set only on purpose",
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
});

/** The one service railway.ts declares by that name. */
async function service(name: string): Promise<ServiceNode> {
    const found = (await services(program)).get(name);
    expect(found, `no service ${name}`).toBeDefined();
    return found!;
}

describe("deploy/railway/railway.ts", () => {
    test("is the foodable partial, so an apply touches only what it owns", () => {
        expect(partial).toBe("foodable");
    });

    test("declares caddy, api and web, and nothing else", async () => {
        expect([...(await services(program)).keys()].sort()).toEqual([
            "api",
            "caddy",
            "web",
        ]);
    });

    test("leaves every variable unmanaged: no service declares one", async () => {
        expect((await compile(program)).variables).toEqual({ managed: false });
        for (const [name, node] of await services(program)) {
            expect(node.variables ?? {}, name).toEqual({});
        }
    });

    // A merge to main deploys nothing: production deploys by hand with
    // `railway up` (cutover.md), so no service is connected to a repository
    // and Railway posts no commit status or GitHub deployment.
    test("declares no source and no custom domain, so nothing ties a service to GitHub or asks Railway's config to register a domain", async () => {
        for (const [name, node] of await services(program)) {
            expect(node.source, name).toBeUndefined();
            expect(node.networking?.customDomains, name).toBeUndefined();
        }
        const text = await Bun.file(
            join(root, "deploy/railway/railway.ts"),
        ).text();
        expect(text).not.toMatch(/\bgithub\(/);
        expect(text).not.toContain("checkSuites");
    });

    test.each([
        ["api", "deploy/Dockerfile.api"],
        ["web", "deploy/Dockerfile.web"],
        ["caddy", "deploy/Dockerfile.caddy"],
    ])(
        "%s builds %s at one replica, the file `railway up` builds with",
        async (name, dockerfile) => {
            const node = await service(name);
            expect(node.build?.builder).toBe("DOCKERFILE");
            expect(node.build?.dockerfilePath).toBe(dockerfile);
            expect(existsSync(join(root, dockerfile)), dockerfile).toBe(true);
            expect(node.deploy?.multiRegionConfig).toEqual({
                [REGION]: { numReplicas: 1 },
            });
        },
    );

    test("the api runs migrate as its pre-deploy, the command compose's migrate step runs", async () => {
        const migrate = (await compose()).migrate!;
        expect(migrate.build?.dockerfile).toBe("deploy/Dockerfile.api");
        const preDeploy = (await service("api")).deploy?.preDeployCommand;
        expect(preDeploy).toEqual([migrate.command!.join(" ")]);
        expect(preDeploy).toEqual(["python -m foodable_api.migrate"]);
    });

    test("caddy, the web and the api go live only when ready: caddy and the web wait on the api's /readyz", async () => {
        for (const name of ["api", "web", "caddy"]) {
            const node = await service(name);
            expect(node.deploy?.healthcheckPath, name).toBe("/readyz");
            expect(node.deploy?.healthcheckTimeout).toBeGreaterThan(0);
        }
        // Only the api migrates.
        for (const name of ["caddy", "web"]) {
            expect((await service(name)).deploy?.preDeployCommand).toBe(
                undefined,
            );
        }
    });

    test("the api runs its image's command with its jobs on; caddy and the web run their image's own", async () => {
        const cmd = await imageCommand("deploy/Dockerfile.api");
        expect(cmd).toBe("python -m foodable_api.serve");
        expect((await service("api")).deploy?.startCommand).toBe(
            `env FOODABLE_JOBS=on ${cmd}`,
        );
        for (const name of ["caddy", "web"]) {
            expect((await service(name)).deploy?.startCommand).toBeUndefined();
        }
    });

    test("no config-as-code file in the repo could change a service's settings on a deploy", () => {
        const found = [
            ...new Bun.Glob("**/railway.{json,toml}").scanSync({
                cwd: root,
                dot: true,
            }),
        ].filter((f) => !f.includes("node_modules"));
        expect(found).toEqual([]);
    });
});

describe("deploy/railway/cutover.md, the deploy and rollback runbook", () => {
    const runbook = () =>
        Bun.file(join(root, "deploy/railway/cutover.md")).text();

    test("backs up and rehearses before a deploy that migrates, then deploys the api before the web and caddy", async () => {
        const text = await runbook();
        const deploy = text.slice(
            text.indexOf("## Deploy"),
            text.indexOf("## Rollback"),
        );
        const backup = deploy.indexOf("pg_dump");
        const rehearse = deploy.indexOf("bun run db:rehearse");
        const api = deploy.indexOf("--service api --environment production");
        const web = deploy.indexOf("--service web");
        const caddy = deploy.indexOf("--service caddy");
        expect(backup).toBeGreaterThan(-1);
        expect(rehearse).toBeGreaterThan(backup);
        expect(api).toBeGreaterThan(rehearse);
        expect(web).toBeGreaterThan(api);
        expect(caddy).toBeGreaterThan(web);
        expect(deploy).toContain("railway up");
        expect(deploy).toContain("/readyz");
        expect(deploy).toContain("dockerfilePath");
    });

    test("rolls back by redeploying the last good deployment, and restores data only from the backup", async () => {
        const text = await runbook();
        const rollback = text.slice(text.indexOf("## Rollback"));
        expect(rollback).toContain("Redeploy");
        expect(rollback).toContain("dump");
        // The pre-split rollback (deleting the split's ledger rows) is gone.
        expect(text).not.toContain("delete from foodable_migrations");
    });

    test("records what the cutover taught: no stop or domain through railway config, the DNS target, and the edge's range", async () => {
        const text = await runbook();
        expect(text).toContain("0 replicas is refused");
        expect(text).toContain("custom domain");
        expect(text).toContain("DNS target");
        expect(text).toContain("TRUSTED_PROXIES");
        expect(text).toContain("private_ranges 100.64.0.0/10");
    });
});
