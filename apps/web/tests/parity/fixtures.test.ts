// The fixtures the TypeScript server made at d3bb0311, before the drain took it
// out. They are frozen now (`parity:fixtures` refuses): the Python api's tests
// check its own signer, digests and locks against them. What is left to check
// here is what still runs without the TS backend: Bun.password, the id seam the
// web keeps, Postgres's hash, and each file's shape.
import { describe, expect, test } from "bun:test";
import { join } from "node:path";
import { DUMMY_PASSWORD_HASH } from "../../src/view/lib/auth.js";
import {
    newId,
    PARITY_IDS_ENV,
    PARITY_ID_NAMESPACE,
    setParityCall,
    uuid5,
} from "../../src/view/lib/ids.js";
import { describeDb } from "../support/db.js";
import { findPgBin } from "../../../../scripts/lib/pg/pg-temp.js";
import { REPO, json, walk } from "./golden-files.js";

const FIXTURES = join(REPO, "apps", "api", "tests", "fixtures");
const fixture = <T>(name: string) => json<T>(join(FIXTURES, name));

describe("passwords.json", () => {
    type Case = {
        name: string;
        algorithm: "argon2id" | "bcrypt";
        plaintext: string;
        hash: string;
        wrong: string;
    };
    const { cases, dummy_hash } = fixture<{
        cases: Case[];
        dummy_hash: {
            hash: string;
            tried: { plaintext: string; verifies: boolean }[];
        };
    }>("passwords.json");

    test("it holds both algorithms, and a bcrypt password over 72 bytes", () => {
        expect(new Set(cases.map((c) => c.algorithm))).toEqual(
            new Set(["argon2id", "bcrypt"]),
        );
        const long = cases.filter(
            (c) =>
                c.algorithm === "bcrypt" &&
                Buffer.byteLength(c.plaintext, "utf8") > 72,
        );
        expect(long.length).toBeGreaterThanOrEqual(2);
        expect(cases.some((c) => c.hash.startsWith("$2a$"))).toBe(true);
        for (const c of cases) {
            expect(c.hash).toStartWith(
                c.algorithm === "argon2id" ? "$argon2id$" : "$2",
            );
        }
    });

    test("each hash verifies its password and no other, as Bun.password says", async () => {
        for (const c of cases) {
            expect(await Bun.password.verify(c.plaintext, c.hash)).toBe(true);
            expect(await Bun.password.verify(c.wrong, c.hash)).toBe(false);
        }
    });

    test("the dummy hash is the one sign-in uses, and nothing verifies against it", async () => {
        expect(dummy_hash.hash).toBe(DUMMY_PASSWORD_HASH);
        for (const t of dummy_hash.tried) {
            expect(
                await Bun.password.verify(t.plaintext, dummy_hash.hash),
            ).toBe(t.verifies);
            expect(t.verifies).toBe(false);
        }
    });
});

describe("export_links.json", () => {
    type File = {
        secrets: { name: string; resolved_secret: string }[];
        refused_secrets: { error: string; thrown: string | null }[];
        links: {
            secret: string;
            user_id: string;
            expires_at_ms: number;
            signing_key: string;
            token: string;
        }[];
    };
    const file = fixture<File>("export_links.json");

    test("each link names a secret the file resolves, and carries a key and a token", () => {
        const names = new Set(file.secrets.map((x) => x.name));
        expect(file.links.length).toBeGreaterThan(0);
        for (const link of file.links) {
            expect(names.has(link.secret)).toBe(true);
            expect(link.signing_key.length).toBeGreaterThan(0);
            expect(link.token.length).toBeGreaterThan(0);
            expect(Number.isInteger(link.expires_at_ms)).toBe(true);
        }
    });

    test("the signing secret is SESSION_SECRET, else OAUTH_CLIENT_SECRET, and short or missing ones are refused (Q33)", () => {
        const byName = Object.fromEntries(
            file.secrets.map((s) => [s.name, s.resolved_secret]),
        );
        expect(byName["session-secret"]).toBe(
            "parity-session-secret-0123456789abcdef",
        );
        expect(byName["falls-back-to-oauth-secret"]).toBe(
            "parity-oauth-client-secret-abcdef0123456789",
        );
        expect(byName["session-secret-wins"]).toBe(byName["session-secret"]);
        for (const r of file.refused_secrets) expect(r.thrown).toBe(r.error);
    });
});

describe("advisory_locks.json", () => {
    test("every key is a string the server builds, and the raw lock is 7314002", () => {
        const file = fixture<{
            hashed: { form: string; key: string; hash: string }[];
            raw: { bigint: number }[];
        }>("advisory_locks.json");
        expect(file.hashed.length).toBeGreaterThanOrEqual(10);
        expect(new Set(file.hashed.map((h) => h.form))).toEqual(
            new Set(["xact", "xact_shared"]),
        );
        for (const h of file.hashed) expect(h.hash).toMatch(/^-?\d+$/);
        expect(file.raw).toEqual([
            expect.objectContaining({ bigint: 7314002 }),
        ]);
        // Shared and exclusive take the same lock id for one recipe.
        const align = file.hashed.filter((h) =>
            h.key.startsWith("recipe-align:"),
        );
        expect(new Set(align.map((a) => a.hash)).size).toBe(1);
    });
});

describeDb(
    (await findPgBin()) !== null,
    "advisory_locks.json, hashed by Postgres",
    (getCtx) => {
        test("each hash is what hashtextextended gives its key", async () => {
            const file = fixture<{ hashed: { key: string; hash: string }[] }>(
                "advisory_locks.json",
            );
            const { sql } = getCtx();
            for (const h of file.hashed) {
                const [row] =
                    (await sql`select hashtextextended(${h.key}, 0)::text as hash`) as {
                        hash: string;
                    }[];
                expect(row!.hash).toBe(h.hash);
            }
        });
    },
);

describe("idempotency_keys.json", () => {
    test("each digest has the shape the server derived", () => {
        const file = fixture<{
            auto: {
                user_id: string;
                meal: never;
                logged_at: string;
                key: string;
            }[];
            import_content_digest: {
                user_id: string;
                input: never;
                digest: string;
            }[];
        }>("idempotency_keys.json");
        expect(file.auto.length).toBeGreaterThan(0);
        for (const a of file.auto) {
            expect(a.key).toMatch(/^auto:[0-9a-f]{64}$/);
        }
        expect(file.import_content_digest.length).toBeGreaterThan(0);
        for (const d of file.import_content_digest) {
            expect(d.digest.length).toBeGreaterThan(0);
        }
    });
});

describe("ids.json", () => {
    test("the seam's first ids, which the Python core/ids.py repeats", () => {
        const file = fixture<{
            namespace: string;
            check: string;
            calls: { call: number; ids: string[] }[];
        }>("ids.json");
        expect(file.namespace).toBe(PARITY_ID_NAMESPACE);
        expect(file.check).toBe(PARITY_ID_NAMESPACE);
        const before = process.env[PARITY_IDS_ENV];
        process.env[PARITY_IDS_ENV] = "1";
        try {
            for (const c of file.calls) {
                setParityCall(c.call);
                expect(c.ids.map(() => newId())).toEqual(c.ids);
                expect(c.ids).toEqual(
                    [0, 1, 2].map((n) =>
                        uuid5(file.namespace, `${c.call}#${n}`),
                    ),
                );
            }
        } finally {
            if (before === undefined) delete process.env[PARITY_IDS_ENV];
            else process.env[PARITY_IDS_ENV] = before;
            setParityCall(0);
        }
    });
});

describe("what the fixtures leave out", () => {
    test("no v1 site cookie fixture", () => {
        for (const path of walk(FIXTURES)) {
            expect(path).not.toMatch(/cookie|nm_site|v1-session/i);
        }
    });
});
