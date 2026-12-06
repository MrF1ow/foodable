// The web renders; the api owns the data (P18, Q53). Nothing under
// apps/web/src may reach the TypeScript backend that P18 removed, open a
// database connection, read DATABASE_URL, run a background job or hold a store
// interface for household data: a page reads the api through `webApi(c)`, and
// a test that needs a database runs the real api beside it from outside
// apps/web/src. Every file Bun loads is scanned (`.tsx`, `.mjs` and the rest),
// and so is every module outside apps/web/src a web file imports. Each check
// has a fixture per known way round it.
import { describe, expect, test } from "bun:test";
import { Glob } from "bun";
import { readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import {
    MODULE_GLOB,
    backendImports,
    dataPathFindings,
    hollowTestFindings,
    jobLoopFindings,
    outsideImportFindings,
    storeFindings,
    type SourceFile,
} from "./web-drain.js";

const ROOT = join(import.meta.dir, "..", "..");
const WEB_SRC = join(ROOT, "apps", "web", "src");

async function webFiles(): Promise<SourceFile[]> {
    const out: SourceFile[] = [];
    for await (const path of new Glob(MODULE_GLOB).scan({ cwd: WEB_SRC })) {
        out.push({ path, text: await Bun.file(join(WEB_SRC, path)).text() });
    }
    return out;
}

const one = (text: string, path = "fool.ts"): SourceFile[] => [{ path, text }];

/** A file's text from disk, or null when there is no such file. */
function readDisk(absolute: string): string | null {
    try {
        return statSync(absolute).isFile()
            ? readFileSync(absolute, "utf8")
            : null;
    } catch {
        return null;
    }
}

const outside = (
    files: SourceFile[],
    read: (absolute: string) => string | null = readDisk,
) => outsideImportFindings(files, WEB_SRC, ROOT, read);

describe("the web holds no backend (P18)", () => {
    test("no web file imports a domain/, db/ or mcp/ module", async () => {
        expect(backendImports(await webFiles())).toEqual([]);
    });

    test("no web file reads DATABASE_URL or opens a database client", async () => {
        expect(dataPathFindings(await webFiles())).toEqual([]);
    });

    test("no web file imports a module outside apps/web/src that opens a database", async () => {
        expect(outside(await webFiles())).toEqual([]);
    });

    test("every file Bun loads is scanned, not only .ts and .js", async () => {
        const kinds = new Set(
            (await webFiles()).map((f) =>
                f.path.slice(f.path.lastIndexOf(".")),
            ),
        );
        expect(kinds.has(".ts")).toBe(true);
        expect(MODULE_GLOB).toBe("**/*.{ts,tsx,js,jsx,mts,cts,mjs,cjs}");
        for (const ext of ["tsx", "jsx", "mts", "cts", "mjs", "cjs"]) {
            const path = `web/fool.${ext}`;
            expect(new Glob(MODULE_GLOB).match(path)).toBe(true);
        }
    });

    test("no web file runs a background job", async () => {
        expect(jobLoopFindings(await webFiles())).toEqual([]);
    });

    test("no web file holds a store interface for household data", async () => {
        expect(storeFindings(await webFiles())).toEqual([]);
    });

    test("no web test file or describe is an empty shell", async () => {
        expect(hollowTestFindings(await webFiles())).toEqual([]);
    });

    test("the TypeScript backend's directories are gone", async () => {
        for (const dir of ["domain", "db", "mcp"]) {
            const any = await Array.fromAsync(
                new Glob(`${dir}/**`).scan({ cwd: WEB_SRC }),
            );
            expect(any).toEqual([]);
        }
    });
});

describe("each way round the database check is caught", () => {
    const evasions: [string, string][] = [
        ["Bun.sql", "export const db = () => Bun.sql`select 1`;"],
        ["new Bun.SQL", "export const db = (u: string) => new Bun.SQL(u);"],
        [
            "Bun.SQL bound",
            "const Db = Bun.SQL;\nexport const db = (u: string) => new Db(u);",
        ],
        ["Bun['SQL']", 'export const db = (u: string) => new Bun["SQL"](u);'],
        [
            "globalThis.Bun.SQL",
            "export const db = (u: string) => new globalThis.Bun.SQL(u);",
        ],
        [
            "SQL destructured from Bun",
            "const { SQL: Db } = Bun;\nexport const db = (u: string) => new Db(u);",
        ],
        [
            "SQL from bun",
            'import { SQL } from "bun";\nexport const db = (u: string) => new SQL(u);',
        ],
        [
            "SQL from bun under an alias",
            'import { Glob, SQL as Database } from "bun";\nexport const db = (u: string) => new Database(u);',
        ],
        [
            "sql from bun",
            'import { sql } from "bun";\nexport const q = () => sql`select 1`;',
        ],
        [
            "bun as a namespace",
            'import * as B from "bun";\nexport const db = (u: string) => new B.SQL(u);',
        ],
        [
            "bun as a default",
            'import B from "bun";\nexport const db = (u: string) => new B.SQL(u);',
        ],
        [
            "dynamic import of bun",
            'export const db = async (u: string) => new (await import("bun")).SQL(u);',
        ],
        [
            "dynamic import of bun, destructured",
            'export async function db(u: string) {\n    const { SQL: S } = await import("bun");\n    return new S(u);\n}',
        ],
        [
            "require of bun",
            'export const db = (u: string) => new (require("bun").SQL)(u);',
        ],
        [
            "a Postgres driver",
            'import postgres from "postgres";\nexport const db = (u: string) => postgres(u);',
        ],
        ["DATABASE_URL", "export const url = process.env.DATABASE_URL;"],
        [
            "DATABASE_URL from parts",
            'export const url = process.env["DATABASE" + "_URL"];',
        ],
        [
            "DATABASE_URL from a template",
            'const kind = "DATABASE";\nexport const url = Bun.env[`${kind}_URL`];',
        ],
        [
            "DATABASE_URL lower-cased",
            'export const url = process.env["database_url".toUpperCase()];',
        ],
        [
            "a name split past the word",
            'const a = "DATA";\nconst b = "BASE_URL";\nexport const url = process.env[a + b];',
        ],
        [
            "a computed name through Bun.env",
            'const pick = (n: string) => Bun.env[n];\nexport const url = pick("X");',
        ],
        [
            "a computed name through import.meta.env",
            "export const read = (n: string) => import.meta.env[n];",
        ],
        [
            "the whole environment",
            'export const urls = Object.entries(process.env).filter(([k]) => k.endsWith("_URL"));',
        ],
        [
            "the environment under another name",
            "const e = process.env;\nexport const pick = (n: string) => e[n];",
        ],
        [
            "Bun.env under another name",
            "const vars = Bun.env;\nexport const read = (n: string) => vars[n];",
        ],
    ];
    for (const [name, text] of evasions) {
        test(name, () => {
            expect(dataPathFindings(one(text))).not.toEqual([]);
        });
    }

    test("a plain read of a named setting is allowed", () => {
        const files: SourceFile[] = [
            {
                path: "names.ts",
                text: 'export const PARITY_NOW_ENV = "FOODABLE_PARITY_NOW";',
            },
            {
                path: "reader.ts",
                text: 'import { PARITY_NOW_ENV } from "./names.js";\nexport const a = process.env[PARITY_NOW_ENV];\nexport const b = process.env["API_URL"];\nexport const c = process.env.OFF_USER_AGENT;\nimport { Glob } from "bun";\nimport type { Server } from "bun";',
            },
        ];
        expect(dataPathFindings(files)).toEqual([]);
    });
});

describe("the council's three fool files (C900) are caught", () => {
    test("a web file that imports the repo's Postgres import helper", () => {
        const fool = one(
            'import { importPublicData } from "../../../../scripts/lib/pg/import-postgres-data.js";\nexport const copyData = importPublicData;',
            "web/fool-a.ts",
        );
        expect(outside(fool)).toEqual([
            "web/fool-a.ts: ../../../../scripts/lib/pg/import-postgres-data.js (scripts/lib/pg/import-postgres-data.ts is a Postgres helper)",
        ]);
    });

    test("a .tsx file that opens Bun.sql", async () => {
        const path = "web/fool-b.tsx";
        expect(new Glob(MODULE_GLOB).match(path)).toBe(true);
        expect(
            dataPathFindings(
                one(
                    "export const db = () => Bun.sql`delete from meals`;",
                    path,
                ),
            ),
        ).toEqual([`${path}: Bun.sql / Bun.SQL`]);
    });

    test("a job loop of recursive setTimeout under a name with no job word", () => {
        expect(
            jobLoopFindings(
                one(
                    "export function startNoticeSync(run){ const tick = async () => { await run(); setTimeout(tick, 60_000); }; setTimeout(tick, 60_000); }",
                    "web/fool-c.ts",
                ),
            ),
        ).toEqual(["web/fool-c.ts: tick sets a timeout to run itself again"]);
    });
});

describe("each way out of apps/web/src to a database is caught", () => {
    const repo = (rel: string) => join(ROOT, rel);
    test("through a module that re-exports a Postgres helper", () => {
        const files = new Map([
            [
                repo("apps/web/scripts/relay.ts"),
                'export * from "../../../scripts/lib/pg/pg-persistent.js";',
            ],
        ]);
        const read = (a: string) => files.get(a) ?? readDisk(a);
        expect(
            outside(
                one('import { x } from "../../scripts/relay.js";', "web/a.ts"),
                read,
            ),
        ).toEqual([
            "web/a.ts: ../../scripts/relay.js (apps/web/scripts/relay.ts imports scripts/lib/pg/pg-persistent.ts is a Postgres helper)",
        ]);
    });

    test("through a module outside the web that opens Bun.SQL itself", () => {
        const files = new Map([
            [
                repo("tools/seed.ts"),
                "export const seed = (u: string) => new Bun.SQL(u);",
            ],
        ]);
        const read = (a: string) => files.get(a) ?? null;
        expect(
            outside(
                one(
                    'import { seed } from "../../../../tools/seed";',
                    "web/b.ts",
                ),
                read,
            ),
        ).toEqual([
            "web/b.ts: ../../../../tools/seed (tools/seed.ts: Bun.sql / Bun.SQL)",
        ]);
    });

    test("through a dynamic import, two modules away", () => {
        const files = new Map([
            [repo("tools/a.mjs"), 'export const go = () => import("./b.cjs");'],
            [repo("tools/b.cjs"), "module.exports = process.env.DATABASE_URL;"],
        ]);
        const read = (a: string) => files.get(a) ?? null;
        expect(
            outside(
                one(
                    'const m = await import("../../../../tools/a.mjs");',
                    "web/c.ts",
                ),
                read,
            ),
        ).toEqual([
            "web/c.ts: ../../../../tools/a.mjs (tools/a.mjs imports tools/b.cjs: DATABASE_URL)",
        ]);
    });

    test("a helper's import that is not on disk is still where it points", () => {
        const read = () => null;
        expect(
            outside(
                one('import "../../../../scripts/lib/pg/gone.js";', "web/d.ts"),
                read,
            ),
        ).toEqual([
            "web/d.ts: ../../../../scripts/lib/pg/gone.js (scripts/lib/pg/gone.js is a Postgres helper)",
        ]);
    });

    test("a package or a pure module outside the web is allowed", () => {
        const files = new Map([
            [repo("packages/tokens/src/index.ts"), "export const ink = 1;"],
        ]);
        const read = (a: string) => files.get(a) ?? null;
        expect(
            outside(
                one(
                    'import { ink } from "../../../../packages/tokens/src/index.js";\nimport { Hono } from "hono";',
                    "web/e.ts",
                ),
                read,
            ),
        ).toEqual([]);
    });
});

describe("each background job and store shape is caught", () => {
    const jobs: [string, string][] = [
        ["setInterval", "setInterval(() => sweep(), 60_000);"],
        [
            "a start…Sweep loop",
            "export function startDraftSweep(): void {\n    setTimeout(run, 1000);\n}",
        ],
        ["a start…Purge loop", "export function startAgentActionPurge() {}"],
        ["a start…Runs loop", "export async function startRestockRuns() {}"],
        [
            "a function that re-arms its own timeout",
            "function poll() {\n    refresh();\n    setTimeout(poll, 5000);\n}\npoll();",
        ],
        [
            "an arrow that re-arms itself through a wrapper",
            "const loop = async () => {\n    await work();\n    setTimeout(() => void loop(), 1000);\n};",
        ],
        [
            "a method that re-arms itself",
            "class Sync {\n    tick() {\n        this.run();\n        setTimeout(() => this.tick(), 1000);\n    }\n}",
        ],
        [
            "a function expression that re-arms itself",
            "const beat = function () {\n    setTimeout(beat, 10);\n};",
        ],
    ];
    for (const [name, text] of jobs) {
        test(name, () => {
            expect(jobLoopFindings(one(text))).not.toEqual([]);
        });
    }

    const stores: [string, string][] = [
        [
            "a store type",
            "export type FoodsStore = { list(): Promise<unknown[]> };",
        ],
        [
            "a store interface",
            "export interface PlansStore { list(): Promise<unknown[]> }",
        ],
        ["a store class", "export class MemoryRecipesStore {}"],
        ["a live store", "export function liveFoodsStore() { return {}; }"],
        [
            "a store under another name",
            "export type FoodsData = {\n    listFoods(householdId: string): Promise<unknown[]>;\n    insertFood(row: unknown): Promise<unknown>;\n};",
        ],
        [
            "a write interface",
            "export interface Plans {\n    deletePlan(id: string): Promise<void>;\n}",
        ],
        [
            "a write arrow member",
            "export type Larder = {\n    setAmount: (id: string, n: number) => Promise<void>;\n};",
        ],
    ];
    for (const [name, text] of stores) {
        test(name, () => {
            expect(storeFindings(one(text))).not.toEqual([]);
        });
    }

    test("read-only rows and a shop record are not stores", () => {
        const text = [
            "export type GroceryStore = { id: string; name: string; sections: string[] };",
            "export type FoodReads = {",
            "    listFoods(householdId: string): Promise<unknown[]>;",
            "    getFoodsByIds(householdId: string, ids: readonly string[]): Promise<Map<string, unknown>>;",
            "};",
            "export function setFlag(on: boolean): void {}",
        ].join("\n");
        expect(storeFindings(one(text))).toEqual([]);
    });

    test("a one-off timer is not a job", () => {
        expect(
            jobLoopFindings(
                one("export const later = () => setTimeout(close, 200);"),
            ),
        ).toEqual([]);
    });

    test("a timer that runs another function, or a debounce, is not a job", () => {
        const text = [
            "function release() {",
            "    setTimeout(drain, 0);",
            "}",
            "function schedule() {",
            "    clearTimeout(timer);",
            "    timer = setTimeout(run, 300);",
            "}",
        ].join("\n");
        expect(jobLoopFindings(one(text))).toEqual([]);
    });
});

describe("each job shape the council found in round 2 is caught (C259)", () => {
    // One fixture per shape, each caught by its own rule: none of them trips
    // another, so turning a rule off turns its fixture red.
    const jobs: [string, string][] = [
        [
            "a while (true) loop that sleeps",
            "export async function poll() {\n    while (true) {\n        await refresh();\n        await Bun.sleep(60_000);\n    }\n}",
        ],
        [
            "a for (;;) loop that awaits a timer",
            "export async function poll() {\n    for (;;) {\n        await refresh();\n        await new Promise((r) => setTimeout(r, 1000));\n    }\n}",
        ],
        [
            "setInterval from node:timers under another name",
            'import { setInterval as every } from "node:timers";\nevery(sweep, 60_000);',
        ],
        [
            "setTimeout from node:timers/promises under another name",
            'import { setTimeout as nap } from "node:timers/promises";\nexport const later = () => nap(1000).then(sweep);',
        ],
        [
            "for await over a timer iterator",
            "export async function run(every: (ms: number) => AsyncIterable<unknown>) {\n    for await (const _ of every(60_000)) await sweep();\n}",
        ],
        ["Bun.cron", 'Bun.cron("*/5 * * * *", sweep);'],
        [
            "a worker",
            'export const jobs = new Worker(new URL("./jobs.ts", import.meta.url));',
        ],
        [
            "globalThis.setInterval under another name",
            "const every = globalThis.setInterval;\nevery(sweep, 60_000);",
        ],
    ];
    for (const [name, text] of jobs) {
        test(name, () => {
            expect(jobLoopFindings(one(text))).not.toEqual([]);
        });
    }

    const reaches: [string, string][] = [
        [
            "child_process",
            'import { spawn } from "node:child_process";\nexport const dump = (u: string) => spawn("psql", [u]);',
        ],
        [
            "Bun.spawn of psql",
            'export const q = (u: string) => Bun.spawn(["psql", u, "-c", "select 1"]);',
        ],
        [
            "Bun.$ of a pg_ tool",
            "export const dump = (u: string) => Bun.$`pg_dump ${u}`;",
        ],
        [
            "a socket from node:net",
            'import { connect } from "node:net";\nexport const open = () => connect(5432, "127.0.0.1");',
        ],
        [
            "Bun.connect",
            'export const open = () => Bun.connect({ hostname: "127.0.0.1", port: 5432, socket: {} });',
        ],
    ];
    for (const [name, text] of reaches) {
        test(name, () => {
            expect(dataPathFindings(one(text))).not.toEqual([]);
        });
    }

    test("a bounded loop, a glob scan, an isIP check and a test's spawn are allowed", () => {
        const text = [
            'import { isIP } from "node:net";',
            "export const ok = (ip: string) => isIP(ip) !== 0;",
            "export async function settle(n: number) {",
            "    for (let i = 0; i < n; i++) await new Promise((r) => setTimeout(r, 0));",
            '    for await (const path of new Bun.Glob("*.ts").scan(".")) void path;',
            "    while (queue.length > 0) queue.shift()!();",
            "}",
            'export const gen = () => Bun.spawn(["bun", "run", "gen:all"]);',
        ].join("\n");
        expect(jobLoopFindings(one(text))).toEqual([]);
        expect(dataPathFindings(one(text))).toEqual([]);
    });
});

describe("an emptied test is caught (C252)", () => {
    test("a describe with no test in it, empty or setup alone", () => {
        const shells = [
            'import { describe, test } from "bun:test";\ndescribe("planRecipe", () => {});\ntest("x", () => {});',
            'describe("dismiss and snooze", () => {\n    const HH = "hh-1";\n});\ntest("x", () => {});',
            'describe("outer", () => {\n    describe("inner", () => {});\n    test("x", () => {});\n});',
        ];
        for (const text of shells) {
            expect(
                hollowTestFindings(one(text, "view/lib/plan.test.ts")),
            ).not.toEqual([]);
        }
    });

    test("a test file with no test at all", () => {
        expect(
            hollowTestFindings(
                one('const HH = "hh-1";\n', "view/lib/rules.test.ts"),
            ),
        ).toEqual(["view/lib/rules.test.ts has no test"]);
    });

    test("a describe that holds a test, an it or a test.each passes, and a module is not a test file", () => {
        const fine = [
            'describe("a", () => {\n    test("b", () => {});\n});',
            'describe("a", () => {\n    it("b", () => {});\n});',
            'describe("a", () => {\n    test.each([1, 2])("b %d", () => {});\n});',
        ];
        for (const text of fine) {
            expect(hollowTestFindings(one(text, "web/a.test.ts"))).toEqual([]);
        }
        expect(
            hollowTestFindings(one('describe("a", () => {});', "web/a.ts")),
        ).toEqual([]);
    });
});
