// No web log line carries a share token or a sign-in handle when the api cannot
// be reached: the real fetch error names the whole api URL, and the web's paths
// for a share read (`/api/v1/recipes/share-views/<token>`) and a sign-in page
// (`/auth/login-sessions/<handle>`) carry the secret in it. These run the whole
// app against a real address nothing listens on, and read every console line.
import { afterAll, beforeAll, describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { installFakeApi } from "../test-support/fake-api.js";
import { SECRET_PATH_PREFIXES } from "../net.js";
import { setApiFetchForTests } from "./api.js";

process.env.OAUTH_CLIENT_ID ||= "test-client-id";
process.env.OAUTH_CLIENT_SECRET ||= "test-client-secret";

const { app } = await import("../index.js");

const TOKEN = "SECRETTOKEN123abcdefSECRETTOKEN";
const HANDLE = "SIGNINHANDLE0123456789abcdef";

type Method = "log" | "error" | "warn" | "info" | "debug";
const METHODS: readonly Method[] = ["log", "error", "warn", "info", "debug"];

/** Every console line written while `fn` runs, each argument as Bun prints it. */
async function consoleLines(fn: () => Promise<void>): Promise<string[]> {
    const lines: string[] = [];
    const saved = METHODS.map((m) => [m, console[m]] as const);
    for (const m of METHODS) {
        console[m] = (...args: unknown[]) => {
            lines.push(
                args
                    .map((a) => (typeof a === "string" ? a : Bun.inspect(a)))
                    .join(" "),
            );
        };
    }
    try {
        await fn();
    } finally {
        for (const [m, original] of saved) console[m] = original;
    }
    return lines;
}

let savedApiUrl: string | undefined;

beforeAll(() => {
    savedApiUrl = process.env.API_URL;
    // Port 1: nothing listens, so the fetch fails as an api that is down does.
    process.env.API_URL = "http://127.0.0.1:1";
    setApiFetchForTests(null);
});

afterAll(() => {
    if (savedApiUrl === undefined) delete process.env.API_URL;
    else process.env.API_URL = savedApiUrl;
    installFakeApi();
});

describe("an api that cannot be reached", () => {
    test("a share page and its document log no share token", async () => {
        const statuses: number[] = [];
        const lines = await consoleLines(async () => {
            for (const path of [`/s/${TOKEN}`, `/s/${TOKEN}.json`]) {
                const res = await app.request(`http://localhost${path}`);
                statuses.push(res.status);
                await res.text();
            }
        });
        expect(statuses).toEqual([502, 502]);
        expect(lines.some((l) => l.includes("api could not be reached"))).toBe(
            true,
        );
        expect(lines.filter((l) => l.includes(TOKEN))).toEqual([]);
    });

    test("a sign-in page logs no sign-in handle", async () => {
        let status = 0;
        const lines = await consoleLines(async () => {
            const res = await app.request(
                `http://localhost/login?ls=${HANDLE}`,
            );
            status = res.status;
            await res.text();
        });
        expect(status).toBe(502);
        expect(lines.some((l) => l.includes("api could not be reached"))).toBe(
            true,
        );
        expect(lines.filter((l) => l.includes(HANDLE))).toEqual([]);
    });
});

describe("the web's secret path prefixes", () => {
    test("are the api's (core/log_paths.py), so neither log prints what the other hides", () => {
        const source = readFileSync(
            join(
                import.meta.dir,
                "../../../api/foodable_api/core/log_paths.py",
            ),
            "utf8",
        );
        const block = source.match(
            /SECRET_PATH_PREFIXES[^=]*=\s*\(([\s\S]*?)\n\)/,
        );
        expect(block).not.toBeNull();
        const api = [...(block?.[1] ?? "").matchAll(/\(([^()]*)\)/g)].map((m) =>
            [...(m[1] ?? "").matchAll(/"([^"]+)"/g)].map((s) => s[1] ?? ""),
        );
        expect(api.length).toBeGreaterThan(0);
        expect(SECRET_PATH_PREFIXES.map((p) => [...p])).toEqual(api);
    });
});
