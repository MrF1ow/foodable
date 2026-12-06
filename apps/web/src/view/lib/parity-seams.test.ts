import { afterEach, describe, expect, test } from "bun:test";
import { now } from "./clock.js";
import { newId, secretBytes, setParityCall } from "./ids.js";
import {
    assertParitySeamsAllowed,
    parityAllowed,
    PARITY_IDS_ENV,
    PARITY_NOW_ENV,
    PARITY_RUN_ENV,
} from "./parity-seams.js";

// What the real deploy looks like: the image sets NODE_ENV=production and
// Railway sets RAILWAY_ENVIRONMENT. Neither says "test".
const IMAGE = { NODE_ENV: "production" };
const RAILWAY = { NODE_ENV: "production", RAILWAY_ENVIRONMENT: "production" };
const RAILWAY_NO_NODE_ENV = { RAILWAY_ENVIRONMENT: "production" };
const RUN = { [PARITY_RUN_ENV]: "1" };
const NOON = "2026-11-30T14:00:00.000Z";

// The parity keys as they were before this file ran, put back after each test.
// Each is spelled out: web-drain.test.ts refuses an environment read by a
// computed name in apps/web/src, tests included.
const saved = {
    NODE_ENV: process.env.NODE_ENV,
    BUN_ENV: process.env.BUN_ENV,
    RAILWAY_ENVIRONMENT: process.env.RAILWAY_ENVIRONMENT,
    FOODABLE_PARITY_RUN: process.env.FOODABLE_PARITY_RUN,
    FOODABLE_PARITY_IDS: process.env.FOODABLE_PARITY_IDS,
    FOODABLE_PARITY_NOW: process.env.FOODABLE_PARITY_NOW,
};

/** Make process.env's parity keys exactly `env`: a key `env` leaves out is unset. */
function setEnv(env: Partial<Record<keyof typeof saved, string>>): void {
    if (env.NODE_ENV === undefined) delete process.env.NODE_ENV;
    else process.env.NODE_ENV = env.NODE_ENV;
    if (env.BUN_ENV === undefined) delete process.env.BUN_ENV;
    else process.env.BUN_ENV = env.BUN_ENV;
    if (env.RAILWAY_ENVIRONMENT === undefined)
        delete process.env.RAILWAY_ENVIRONMENT;
    else process.env.RAILWAY_ENVIRONMENT = env.RAILWAY_ENVIRONMENT;
    if (env.FOODABLE_PARITY_RUN === undefined)
        delete process.env.FOODABLE_PARITY_RUN;
    else process.env.FOODABLE_PARITY_RUN = env.FOODABLE_PARITY_RUN;
    if (env.FOODABLE_PARITY_IDS === undefined)
        delete process.env.FOODABLE_PARITY_IDS;
    else process.env.FOODABLE_PARITY_IDS = env.FOODABLE_PARITY_IDS;
    if (env.FOODABLE_PARITY_NOW === undefined)
        delete process.env.FOODABLE_PARITY_NOW;
    else process.env.FOODABLE_PARITY_NOW = env.FOODABLE_PARITY_NOW;
}

afterEach(() => {
    setEnv(saved);
    setParityCall(0);
});

describe("where a parity variable may take effect", () => {
    test("in a test or a parity run", () => {
        expect(parityAllowed({ NODE_ENV: "test" })).toBe(true);
        expect(parityAllowed({ BUN_ENV: "test" })).toBe(true);
        expect(parityAllowed(RUN)).toBe(true);
    });

    test("not in the deploy, whatever else is set", () => {
        expect(parityAllowed({})).toBe(false);
        expect(parityAllowed(IMAGE)).toBe(false);
        expect(parityAllowed(RAILWAY)).toBe(false);
        expect(parityAllowed(RAILWAY_NO_NODE_ENV)).toBe(false);
        // A marker does not unlock a production-like deploy.
        expect(parityAllowed({ ...IMAGE, ...RUN })).toBe(false);
        expect(parityAllowed({ ...RAILWAY_NO_NODE_ENV, ...RUN })).toBe(false);
        expect(parityAllowed({ ...RAILWAY, NODE_ENV: "test" })).toBe(false);
    });

    test("the run marker is exactly 1", () => {
        for (const v of ["0", "true", "yes", " 1", ""]) {
            expect(parityAllowed({ [PARITY_RUN_ENV]: v })).toBe(false);
        }
    });
});

describe("startup refuses a parity variable outside a test or a parity run", () => {
    test("the id seam in the deploy's environment", () => {
        for (const env of [IMAGE, RAILWAY, RAILWAY_NO_NODE_ENV, {}]) {
            expect(() =>
                assertParitySeamsAllowed({ ...env, [PARITY_IDS_ENV]: "1" }),
            ).toThrow(PARITY_IDS_ENV);
        }
    });

    test("any value is a mistake there, not just 1 ('0' is non-empty)", () => {
        for (const v of ["0", "true", "yes"]) {
            expect(() =>
                assertParitySeamsAllowed({ ...IMAGE, [PARITY_IDS_ENV]: v }),
            ).toThrow(PARITY_IDS_ENV);
        }
    });

    test("the clock seam, a good instant or a bad one", () => {
        for (const v of [NOON, "next monday"]) {
            expect(() =>
                assertParitySeamsAllowed({ ...RAILWAY, [PARITY_NOW_ENV]: v }),
            ).toThrow(PARITY_NOW_ENV);
        }
    });

    test("the run marker itself in the deploy", () => {
        expect(() => assertParitySeamsAllowed({ ...RAILWAY, ...RUN })).toThrow(
            PARITY_RUN_ENV,
        );
    });

    test("a marker does not make the deploy a parity run", () => {
        expect(() =>
            assertParitySeamsAllowed({
                ...RAILWAY,
                ...RUN,
                [PARITY_IDS_ENV]: "1",
            }),
        ).toThrow();
    });

    test("a parity run and a test pass", () => {
        const set = { [PARITY_IDS_ENV]: "1", [PARITY_NOW_ENV]: NOON };
        expect(() =>
            assertParitySeamsAllowed({ ...RUN, ...set }),
        ).not.toThrow();
        expect(() =>
            assertParitySeamsAllowed({ NODE_ENV: "test", ...set }),
        ).not.toThrow();
    });

    test("nothing set passes, in the deploy too", () => {
        expect(() => assertParitySeamsAllowed({})).not.toThrow();
        expect(() => assertParitySeamsAllowed(RAILWAY)).not.toThrow();
    });
});

describe("the id seam in the deploy", () => {
    test("ids and secrets stay random with the variable set, so a restart cannot repeat them", () => {
        for (const env of [IMAGE, RAILWAY, RAILWAY_NO_NODE_ENV]) {
            setEnv({ ...env, [PARITY_IDS_ENV]: "1" });
            setParityCall(0);
            const first = [newId(), newId(), secretBytes(16).toString("hex")];
            // A restart: the counter starts again at 0.
            setParityCall(0);
            const second = [newId(), newId(), secretBytes(16).toString("hex")];
            for (let i = 0; i < first.length; i++)
                expect(second[i]).not.toBe(first[i]!);
            // Version 4, not the parity run's version 5.
            expect(first[0]![14]).toBe("4");
        }
    });

    test("with a marker as well, still random", () => {
        setEnv({ ...RAILWAY, ...RUN, [PARITY_IDS_ENV]: "1" });
        setParityCall(0);
        expect(newId()).not.toBe(newId());
        expect(newId()[14]).toBe("4");
    });
});

describe("the id seam in a parity run", () => {
    test("1 gives the same ids again after a restart", () => {
        setEnv({ ...RUN, [PARITY_IDS_ENV]: "1" });
        setParityCall(0);
        const first = [newId(), secretBytes(16).toString("hex")];
        setParityCall(0);
        expect([newId(), secretBytes(16).toString("hex")]).toEqual(first);
        expect(first[0]![14]).toBe("5");
    });

    test("a test counts as a parity run", () => {
        setEnv({ NODE_ENV: "test", [PARITY_IDS_ENV]: "1" });
        setParityCall(0);
        const a = newId();
        setParityCall(0);
        expect(newId()).toBe(a);
    });

    test("a value other than 1 is ignored: the ids stay random", () => {
        for (const v of ["0", "true", "yes", "2", " 1"]) {
            setEnv({ ...RUN, [PARITY_IDS_ENV]: v });
            setParityCall(0);
            const a = newId();
            setParityCall(0);
            expect(newId()).not.toBe(a);
            expect(a[14]).toBe("4");
        }
    });
});

describe("the clock seam in a parity run", () => {
    test("a bad value still fails loudly there", () => {
        setEnv({ ...RUN, [PARITY_NOW_ENV]: "next monday" });
        expect(() => now()).toThrow(PARITY_NOW_ENV);
    });
});

describe("the entrypoint", () => {
    // `bun src/index.ts` is the deploy's command (Dockerfile CMD). The child
    // listens on a free port (PORT=0), never the dev server's, and is stopped
    // as soon as it says it is listening: a guard that did not refuse would
    // otherwise leave a server running.
    async function boot(env: Record<string, string>) {
        const proc = Bun.spawn(
            [process.execPath, "--no-env-file", "src/index.ts"],
            {
                cwd: `${import.meta.dir}/../../..`,
                env: { PATH: process.env.PATH ?? "", PORT: "0", ...env },
                stdout: "pipe",
                stderr: "pipe",
            },
        );
        let out = "";
        const decoder = new TextDecoder();
        const pump = async (stream: ReadableStream<Uint8Array>) => {
            for await (const chunk of stream) {
                out += decoder.decode(chunk);
                if (out.includes("listening")) proc.kill();
            }
        };
        const [, , code] = await Promise.all([
            pump(proc.stdout),
            pump(proc.stderr),
            proc.exited,
        ]);
        return { code, out };
    }

    test("does not start in the deploy's environment with a parity variable set", async () => {
        const { code, out } = await boot({
            ...RAILWAY,
            SESSION_SECRET: "x".repeat(40),
            OAUTH_CLIENT_ID: "parity-client",
            OAUTH_CLIENT_SECRET: "parity-client-secret",
            [PARITY_IDS_ENV]: "1",
        });
        expect(out).toContain(PARITY_IDS_ENV);
        expect(out).not.toContain("listening");
        expect(code).toBe(1);
    });
});
