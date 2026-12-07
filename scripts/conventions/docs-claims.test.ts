// What the agent and deploy docs say against what the repo holds: each check
// is a sentence a reader would act on, held to the file it is about.
import { describe, expect, test } from "bun:test";
import { join } from "node:path";
import { classifyPath } from "./conventions";
import { prose } from "./prose";

const root = join(import.meta.dir, "../..");
const read = (path: string) => Bun.file(join(root, path)).text();

/** The fenced code blocks of a Markdown text, each with where it starts. */
function codeBlocks(md: string): { at: number; text: string }[] {
    return [...md.matchAll(/^```[^\n]*\n([\s\S]*?)^```/gm)].map((m) => ({
        at: m.index,
        text: m[1] ?? "",
    }));
}

/**
 * Where the checklist repeats `cutover.md` instead of pointing at it: a
 * cutover step's bold title used as a checklist item, a backup or rehearsal
 * command, or a "step N" that `cutover.md` has no step for.
 */
function repeatsCutover(checklist: string, cutover: string): string[] {
    const steps = [...cutover.matchAll(/^(\d+)\. \*\*([^*]+?)\.?\*\*/gm)];
    const numbers = new Set(steps.map((m) => m[1]));
    const found: string[] = [];
    for (const [, , title] of steps) {
        if (
            checklist.includes(`**${title}.**`) ||
            checklist.includes(`**${title}**`)
        )
            found.push(`repeats the step "${title}"`);
    }
    for (const cmd of ["pg_dump", "db:rehearse"])
        if (checklist.includes(cmd)) found.push(`runs ${cmd} itself`);
    for (const m of checklist.matchAll(/\bsteps? (\d+)\b/g))
        if (!numbers.has(m[1]))
            found.push(`cites step ${m[1]}, which cutover.md lacks`);
    return found;
}

describe("docs/deploy-checklist.md", () => {
    test("points at cutover.md's steps and repeats none of them", async () => {
        const cutover = await read("deploy/railway/cutover.md");
        expect(
            repeatsCutover(await read("docs/deploy-checklist.md"), cutover),
        ).toEqual([]);
        // The check itself: a checklist that copies the backup step is caught.
        expect(
            repeatsCutover(
                "- [ ] **Back up.** A full `pg_dump` of production.\n",
                cutover,
            ),
        ).toEqual(['repeats the step "Back up"', "runs pg_dump itself"]);
    });
});

describe("where the docs say Bun is pinned", () => {
    test("each pin the docs name is in its file, and packageManager is named only if package.json has it", async () => {
        const pkg = (await Bun.file(join(root, "package.json")).json()) as {
            packageManager?: string;
        };
        const docs = [
            "README.md",
            "CONTRIBUTING.md",
            "docs/self-hosting.md",
            ".claude/skills/foodable-setup/SKILL.md",
        ];
        for (const doc of docs) {
            const text = await read(doc);
            if (pkg.packageManager === undefined)
                expect(text).not.toContain("packageManager");
        }
        const hosting = await read("docs/self-hosting.md");
        expect(hosting).toContain(
            "`bun-version` in `.github/workflows/ci.yml`",
        );
        expect(await read(".github/workflows/ci.yml")).toMatch(
            /bun-version: \d+\.\d+\.\d+/,
        );
        for (const file of ["deploy/Dockerfile.web", "deploy/Dockerfile.api"])
            expect(await read(file)).toMatch(/^FROM oven\/bun:\d+\.\d+\.\d+/m);
    });
});

describe("SECURITY_MODEL.md", () => {
    // The settings that decide which address rate limits and bans key on.
    const SETTINGS = [
        ["TRUSTED_PROXIES", "deploy/Caddyfile"],
        ["CLIENT_IP_SOURCE", "apps/api/foodable_api/core/config.py"],
        ["TRUSTED_PROXY_CIDRS", "apps/api/foodable_api/core/config.py"],
        ["CLOUDFLARE_ORIGIN_SECRET", "apps/api/foodable_api/core/config.py"],
    ] as const;

    test("names every client-address setting the deploy reads, and lists the origin secret as a credential", async () => {
        const model = await read("SECURITY_MODEL.md");
        const missing: string[] = [];
        for (const [name, reader] of SETTINGS) {
            if (!(await read(reader)).includes(name))
                missing.push(`${reader} no longer reads ${name}`);
            if (!new RegExp(`\`${name}[\`=]`).test(model))
                missing.push(`the model leaves out ${name}`);
        }
        if (!model.includes("CF-Connecting-IP"))
            missing.push("the model leaves out CF-Connecting-IP");
        const credentials =
            model.split("\n").find((l) => l.startsWith("- **Credentials:**")) ??
            "";
        if (!credentials.includes("`CLOUDFLARE_ORIGIN_SECRET`"))
            missing.push(
                "the credentials list leaves out CLOUDFLARE_ORIGIN_SECRET",
            );
        expect(missing).toEqual([]);
    });
});

describe("foodable-setup's fork step", () => {
    test("the reset and the force push are separate blocks, with a stop to ask between them", async () => {
        const skill = await read(".claude/skills/foodable-setup/SKILL.md");
        const blocks = codeBlocks(skill);
        const reset = blocks.find((b) => b.text.includes("reset --hard"));
        const push = blocks.find((b) => /git push --force/.test(b.text));
        expect(reset).toBeDefined();
        expect(push).toBeDefined();
        expect(reset).not.toBe(push);
        expect(reset!.at).toBeLessThan(push!.at);
        expect(skill.slice(reset!.at, push!.at)).toContain("**Stop and ask**");
        expect(push!.text).toMatch(/--force-with-lease=main:/);
    });
});

describe("docs/agents/mcp-server.md's tool recipe", () => {
    // Every file that holds the tool list or its recordings, so an agent that
    // adds a tool meets each one in the recipe before a test names it.
    const PINS = [
        "apps/api/foodable_api/core/mcp_order.py",
        "apps/api/tests/snapshots/tools-list.snapshot.json",
        "apps/api/tests/mcp/test_snapshot.py",
        "apps/api/tests/mcp/test_entry.py",
        "apps/api/tests/parity/test_parity.py",
        "apps/api/tests/parity/test_argument_kinds.py",
        "apps/api/tests/support/parity_ported.py",
        "apps/web/tests/parity/calls.test.ts",
        "apps/web/tests/parity/goldens.test.ts",
    ];

    test("names every file that pins the tool list, and asks the owner first", async () => {
        const doc = await read("docs/agents/mcp-server.md");
        const start = doc.indexOf("### Adding, renaming or removing a tool");
        expect(start).toBeGreaterThanOrEqual(0);
        const end = doc.indexOf("\n## ", start);
        const recipe = doc.slice(start, end < 0 ? undefined : end);
        const missing: string[] = [];
        for (const path of PINS) {
            if (!(await Bun.file(join(root, path)).exists()))
                missing.push(`${path} is gone`);
            // The recipe names a file by its path under its app.
            const under = path
                .replace(/^apps\/(?:api|web)\//, "")
                .replace(/^foodable_api\//, "");
            if (!recipe.includes(under))
                missing.push(`the recipe leaves out ${under}`);
        }
        if (!/ask the owner/i.test(recipe))
            missing.push("the recipe never says to ask the owner");
        expect(missing).toEqual([]);
    });
});

/**
 * The backticked code paths in a doc that exist nowhere: each is looked up
 * from the repo root and from each of `under`. Paths with a placeholder
 * (`<domain>`, `*`) and the doc's own `keep` list are skipped.
 */
async function missingPaths(
    doc: string,
    under: readonly string[],
    keep: readonly string[] = [],
): Promise<string[]> {
    const text = await read(doc);
    const missing = new Set<string>();
    for (const m of text.matchAll(/`([\w./-]+\.(?:ts|py|sql|css|js))`/g)) {
        const path = m[1] ?? "";
        if (path.startsWith("/") || keep.includes(path)) continue;
        let found = false;
        for (const base of ["", ...under])
            if (await Bun.file(join(root, base, path)).exists()) found = true;
        if (!found) missing.add(path);
    }
    return [...missing];
}

/** "`name` in `path`" and "`name` (`path`)": each name must be in its file. */
async function missingSymbols(doc: string): Promise<string[]> {
    const text = (await read(doc)).replace(/\s+/g, " ");
    const missing: string[] = [];
    const cited = /`(\w+)(?:\(\))?`(?: in | \()`([\w./-]+\.(?:ts|py))`/g;
    for (const [, name, path] of text.matchAll(cited)) {
        const file = Bun.file(join(root, path ?? ""));
        if (!(await file.exists()) || !(await file.text()).includes(name ?? ""))
            missing.push(`${name} in ${path}`);
    }
    return missing;
}

describe("scripts/parity/README.md", () => {
    test("says the tool recorder is retired, and names only files that exist", async () => {
        const readme = await read("scripts/parity/README.md");
        expect(readme).toContain("The tool recorder is retired.");
        expect(readme).not.toMatch(/parity:record` runs/);
        expect(
            await missingPaths("scripts/parity/README.md", [
                "scripts/parity",
                "apps/web/tests/parity",
                "apps/api/foodable_api",
                "apps/api/tests/parity",
                "db/migrations",
            ]),
        ).toEqual([]);
    });
});

describe("the widget style guide and the design README", () => {
    // The v1 partials the guide keeps as the record of the rules v2 kept; it
    // says at the top that they are gone.
    const RETIRED_V1 = [
        "shared/base.css",
        "shared/form.css",
        "shared/macros.css",
        "shared/ring.css",
        "shared/table.css",
        "macros.css",
        "ring.css",
        "trend.css",
    ];

    test("point at files and symbols that exist", async () => {
        const guide = "packages/widgets/STYLE_GUIDE.md";
        expect(
            await missingPaths(
                guide,
                [
                    "packages/widgets",
                    "packages/widgets/src",
                    "packages/widgets/src/shared",
                    "packages/widgets/src/shared/v2",
                    "apps/web/public/app",
                ],
                RETIRED_V1,
            ),
        ).toEqual([]);
        expect(await missingSymbols(guide)).toEqual([]);
        expect(await missingPaths("design/README.md", [])).toEqual([]);
    });
});

describe("SECURITY_MODEL.md's entry points", () => {
    test("have the share links' row, and /api/v1/* leaves the share views out", async () => {
        const model = await read("SECURITY_MODEL.md");
        const rows = model.split("\n").filter((l) => l.startsWith("| "));
        const share = rows.find((l) => l.startsWith("| Share links"));
        expect(share).toBeDefined();
        for (const said of [
            "`GET /s/{token}`",
            "/share-views/{token}",
            "`mcp-share-links`",
            "Rate limited",
            "same 404",
        ])
            expect(share).toContain(said);
        const api = rows.find((l) => l.startsWith("| `/api/v1/*`"));
        expect(api).toContain("except the share views");
        // The routes the row names, and the one 404 it promises.
        const routes = await read(
            "apps/api/foodable_api/domains/recipes/routes.py",
        );
        expect(routes).toContain('"/share-views/{token}"');
        expect(routes).toContain('"/share-views/{token}/document"');
        expect(routes).toContain("Every refusal is the same 404");
        expect(await read("apps/web/src/web/routes/share-links.ts")).toContain(
            'router.get("/s/:file"',
        );
    });
});

describe("the fork and upgrade recipes", () => {
    test("stay on main while the latest release predates deploy/railway/railway.ts", async () => {
        for (const doc of [
            ".claude/skills/foodable-setup/SKILL.md",
            "docs/self-hosting.md",
        ]) {
            const text = await read(doc);
            expect(text).toMatch(
                /git cat-file -e [^\n]*deploy\/railway\/railway\.ts/,
            );
            expect(text).toContain("next release cut after the split");
            // No release version is named as the one with the three services.
            expect(text).not.toMatch(/git merge v\d/);
        }
        const skill = await read(".claude/skills/foodable-setup/SKILL.md");
        const check = skill.indexOf("git cat-file -e");
        expect(check).toBeLessThan(skill.indexOf("reset --hard"));
    });
});

describe("what the api's agent docs say is enforced", () => {
    test("the repository rule's grandfathered reads, the domains with test_tools.py, and which secrets stop the boot", async () => {
        const naming = await read("apps/api/tests/core/test_naming.py");
        const list = naming.slice(naming.indexOf("GRANDFATHERED = {"));
        const grandfathered = list
            .slice(0, list.indexOf("}"))
            .split("\n")
            .filter((l) => l.trim().startsWith("(")).length;
        const words = [
            "zero",
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
        ];
        const apiDoc = await read("apps/api/CLAUDE.md");
        expect(apiDoc.toLowerCase()).toContain(
            `${words[grandfathered]} repository reads that predate the rule`,
        );
        expect(apiDoc).toContain("GRANDFATHERED");
        expect(await read("CLAUDE.md")).toContain("grandfathered");

        // The domains mcp-server.md says have a test_tools.py are the ones that do.
        const domains = join(root, "apps/api/tests/domains");
        const have = [...new Bun.Glob("*/test_tools.py").scanSync(domains)]
            .map((p) => p.split("/")[0])
            .sort();
        const mcp = await read("docs/agents/mcp-server.md");
        const named = mcp.match(
            /only ((?:`\w+`(?:, | and )?)+) have one today/,
        );
        expect(named).not.toBeNull();
        expect(
            [...(named?.[1] ?? "").matchAll(/`(\w+)`/g)]
                .map((m) => m[1])
                .sort(),
        ).toEqual(have);
        const pattern = mcp.match(
            /`(\w+)`'s spec in `domains\/(\w+)\/schemas\.py` is the pattern/,
        );
        expect(have).toContain(pattern?.[2]);

        // Settings.from_env stops without both secrets, and never asks for the id.
        const config = await read("apps/api/foodable_api/core/config.py");
        expect(config).toContain(
            "SESSION_SECRET is unset and so is its fallback OAUTH_CLIENT_SECRET",
        );
        expect(config).not.toMatch(/Missing OAUTH_CLIENT_ID/);
        const hosting = await read("docs/self-hosting.md");
        const row = (name: string) =>
            hosting
                .split("\n")
                .find((l) => l.startsWith(`| \`${name}\``))
                ?.split("|")[2]
                ?.trim();
        expect(row("OAUTH_CLIENT_ID")).toBe("no");
        expect(row("OAUTH_CLIENT_SECRET")).toBe("this or `SESSION_SECRET`");
        expect(row("SESSION_SECRET")).toBe("this or `OAUTH_CLIENT_SECRET`");
    });
});

/** Tracked files under `paths`, from git. */
function tracked(...paths: string[]): string[] {
    const proc = Bun.spawnSync(["git", "ls-files", "--", ...paths], {
        cwd: root,
        stdout: "pipe",
        stderr: "pipe",
    });
    if (proc.exitCode !== 0) throw new Error(proc.stderr.toString());
    return proc.stdout.toString().split("\n").filter(Boolean);
}

describe("scripts/test.ts's usage lines", () => {
    test("name test files that exist, besides the one-letter placeholders", async () => {
        const header = (await read("scripts/test.ts"))
            .split("\n")
            .filter((l) => l.startsWith("//   bun run test"));
        expect(header.length).toBeGreaterThan(0);
        const missing: string[] = [];
        for (const line of header)
            for (const [path] of line.matchAll(/[\w./-]+\/[\w.-]+\.test\.ts/g))
                if (
                    !/\/[a-z]\.test\.ts$/.test(path) &&
                    !(await Bun.file(join(root, path)).exists())
                )
                    missing.push(path);
        expect(missing).toEqual([]);
    });
});

describe("CONTRIBUTING.md's blast-radius table", () => {
    test("names a workspace's package.json in the high row exactly when classifyPath rates it high", async () => {
        const high =
            (await read("CONTRIBUTING.md"))
                .split("\n")
                .find((l) => l.startsWith("| **high**")) ?? "";
        expect(high).toContain("`package.json`");
        const wrong: string[] = [];
        for (const path of tracked("*package.json")) {
            if (path === "package.json" || path.includes("node_modules"))
                continue;
            const dir = path.replace(/package\.json$/, "");
            const isHigh = classifyPath(path).level === "high";
            if (isHigh !== high.includes(`\`${dir}\``))
                wrong.push(`${path} is ${classifyPath(path).level}`);
        }
        expect(wrong).toEqual([]);
    });
});

describe("the comments in apps", () => {
    // The web has no stores of its own: the api serves every area.
    const STILL_IN_TS =
        /\bstill (?:served |serves |read |reads |kept |lives? )?(?:from |in |by )?(?:the )?(?:TS|TypeScript)\b/i;

    test("never say an area is still served from TypeScript", async () => {
        const found: string[] = [];
        for (const path of tracked("apps")) {
            const file = Bun.file(join(root, path));
            if (!(await file.exists())) continue;
            for (const { line, text } of prose(path, await file.text()))
                if (STILL_IN_TS.test(text)) found.push(`${path}:${line}`);
        }
        expect(found).toEqual([]);
    });
});
