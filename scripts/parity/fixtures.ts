// `bun run parity:fixtures`
//
// Writes the values only the TypeScript server can make, as JSON under
// apps/api/tests/fixtures/, for the Python api's tests to read:
//
//   passwords.json         argon2id and bcrypt PHC strings the server's own
//                          Bun.password produced, a bcrypt password over 72
//                          bytes and the dummy hash sign-in verifies against
//   export_links.json      download links signed for fixed inputs, and the
//                          signing secret each environment resolves
//   advisory_locks.json    the key of every advisory lock the server takes and
//                          what Postgres hashes it to
//   idempotency_keys.json  the content digests that name a logged meal
//   ids.json               the id seam's namespace and its first ids
//
// A password hash carries a random salt, so running this again writes new
// strings; each one still verifies, which apps/server/tests/parity/
// fixtures.test.ts checks. No file here is a cookie of the old site session:
// the api does not carry that cookie over.
import { SQL } from "bun";
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { mealIdempotencyKey } from "../../apps/server/src/db/nutrition.js";
import {
    createTestDatabase,
    ensureTemplate,
} from "../../apps/server/src/db/testing/pg-temp.js";
import { DUMMY_PASSWORD_HASH } from "../../apps/server/src/domain/auth.js";
import {
    deriveExportSigningKey,
    signExportToken,
} from "../../apps/server/src/domain/export-link.js";
import {
    newId,
    PARITY_IDS_ENV,
    PARITY_ID_NAMESPACE,
    setParityCall,
    uuid5,
} from "../../apps/server/src/domain/ids.js";
import { PARITY_RUN_ENV } from "../../apps/server/src/domain/parity-seams.js";
import { startParityRun } from "../../apps/server/tests/parity/run-guard.js";
import { rowContentDigest } from "../../apps/server/src/domain/import.js";
import { resolveSessionSigningSecret } from "../../apps/server/src/site-session.js";

const OUT = join(
    import.meta.dir,
    "..",
    "..",
    "apps",
    "api",
    "tests",
    "fixtures",
);

const OWNER = "00000000-0000-4000-8000-010000000001";
const HOUSEHOLD = "00000000-0000-4000-8000-020000000001";

function write(name: string, body: unknown): void {
    mkdirSync(OUT, { recursive: true });
    writeFileSync(join(OUT, name), JSON.stringify(body, null, 2) + "\n");
    console.log(`wrote ${name}`);
}

export async function passwordFixtures() {
    const long = "correct horse battery staple ".repeat(4); // 116 bytes
    const unicode = "pässwörd-日本語-".repeat(8); // over 72 bytes, multi-byte
    const exactly72 = "a".repeat(72);
    const cases: {
        name: string;
        algorithm: string;
        plaintext: string;
        hash: string;
        wrong: string;
        note?: string;
    }[] = [];
    const add = async (
        name: string,
        plaintext: string,
        algorithm: "argon2id" | "bcrypt",
        note?: string,
        hash?: string,
    ) => {
        cases.push({
            name,
            algorithm,
            plaintext,
            hash:
                hash ??
                (await Bun.password.hash(
                    plaintext,
                    algorithm === "bcrypt"
                        ? { algorithm, cost: 10 }
                        : { algorithm },
                )),
            wrong: `${plaintext}!`,
            ...(note ? { note } : {}),
        });
    };
    await add(
        "argon2id",
        "parity-password",
        "argon2id",
        "Bun.password.hash's default",
    );
    await add("argon2id-unicode", "pässwörd-日本語", "argon2id");
    await add("bcrypt", "parity-password", "bcrypt");
    await add("bcrypt-exactly-72-bytes", exactly72, "bcrypt");
    await add(
        "bcrypt-over-72-bytes",
        long,
        "bcrypt",
        "Bun pre-hashes a password over 72 bytes with SHA-512 before bcrypt; the digest is the raw 64 bytes. Python: bcrypt.checkpw(hashlib.sha512(pw).digest(), hash).",
    );
    await add(
        "bcrypt-over-72-bytes-multibyte",
        unicode,
        "bcrypt",
        "Counted in UTF-8 bytes, not characters.",
    );
    const bcrypt = cases.find((c) => c.name === "bcrypt")!;
    await add(
        "bcrypt-2a-prefix",
        bcrypt.plaintext,
        "bcrypt",
        "The same hash under the older $2a$ prefix: accepted.",
        bcrypt.hash.replace(/^\$2b\$/, "$2a$"),
    );
    return {
        generated_by: "bun run parity:fixtures",
        cases,
        dummy_hash: {
            hash: DUMMY_PASSWORD_HASH,
            note: "Sign-in verifies an unknown email against this fixed bcrypt hash, so the time taken does not give the email away. Nothing verifies against it; verifying must answer false, and not raise, whatever the length.",
            tried: await Promise.all(
                ["", "parity-password", "x".repeat(100)].map(
                    async (plaintext) => ({
                        plaintext,
                        verifies: await Bun.password.verify(
                            plaintext,
                            DUMMY_PASSWORD_HASH,
                        ),
                    }),
                ),
            ),
        },
    };
}

function exportLinkFixtures() {
    const secrets = [
        {
            name: "session-secret",
            env: { SESSION_SECRET: "parity-session-secret-0123456789abcdef" },
        },
        {
            name: "falls-back-to-oauth-secret",
            env: {
                OAUTH_CLIENT_SECRET:
                    "parity-oauth-client-secret-abcdef0123456789",
            },
        },
        {
            name: "session-secret-wins",
            env: {
                SESSION_SECRET: "parity-session-secret-0123456789abcdef",
                OAUTH_CLIENT_SECRET:
                    "parity-oauth-client-secret-abcdef0123456789",
            },
        },
    ];
    const saved = {
        s: process.env.SESSION_SECRET,
        o: process.env.OAUTH_CLIENT_SECRET,
    };
    const resolved = secrets.map((s) => {
        delete process.env.SESSION_SECRET;
        delete process.env.OAUTH_CLIENT_SECRET;
        Object.assign(process.env, s.env);
        const originalWarn = console.warn;
        console.warn = () => {};
        try {
            return { ...s, resolved_secret: resolveSessionSigningSecret() };
        } finally {
            console.warn = originalWarn;
        }
    });
    const refused = [
        {
            env: { SESSION_SECRET: "too-short" },
            error: "SESSION_SECRET must be at least 32 characters",
        },
        { env: {}, error: "OAUTH_CLIENT_SECRET is required for site sessions" },
    ].map((c) => {
        delete process.env.SESSION_SECRET;
        delete process.env.OAUTH_CLIENT_SECRET;
        Object.assign(process.env, c.env);
        try {
            resolveSessionSigningSecret();
            return { ...c, thrown: null };
        } catch (err) {
            return { ...c, thrown: (err as Error).message };
        }
    });
    if (saved.s === undefined) delete process.env.SESSION_SECRET;
    else process.env.SESSION_SECRET = saved.s;
    if (saved.o === undefined) delete process.env.OAUTH_CLIENT_SECRET;
    else process.env.OAUTH_CLIENT_SECRET = saved.o;

    const expiresAtMs = Date.parse("2026-12-01T15:00:00.000Z");
    const links = resolved.map((s) => ({
        secret: s.name,
        user_id: OWNER,
        expires_at_ms: expiresAtMs,
        signing_key: deriveExportSigningKey(s.resolved_secret),
        token: signExportToken(OWNER, expiresAtMs, s.resolved_secret),
    }));
    return {
        generated_by: "bun run parity:fixtures",
        format: "e1.<user id>.<expiry, epoch seconds>.<hmac sha256 hex over the first three parts, keyed by deriveExportSigningKey(secret)>",
        secrets: resolved,
        refused_secrets: refused,
        links,
        // A link is valid until its expiry second; verify(token, now_ms) is
        // true for now_ms below expires_at_ms and false from it on.
        verify: {
            valid_before_ms: expiresAtMs,
            user_id: OWNER,
        },
    };
}

async function advisoryLockFixtures() {
    // Every form the server takes, with the key it builds for the ids below.
    const recipe = "00000000-0000-4000-8000-090000000001";
    const user = OWNER;
    const ingredient = "00000000-0000-4000-8000-0a0000000001";
    const store = "00000000-0000-4000-8000-030000000001";
    const family = "00000000-0000-4000-8000-060000000001";
    const entries: { form: string; key: string; source: string }[] = [
        {
            form: "xact",
            key: `shared-recipe-import:${HOUSEHOLD}`,
            source: "src/sharing-import.ts",
        },
        {
            form: "xact",
            key: `bulk:${HOUSEHOLD}:saved-delete`,
            source: "src/db/bulk.ts bulkLockKey",
        },
        {
            form: "xact",
            key: `grocery-line:${HOUSEHOLD}:${store}:${family}`,
            source: "src/db/grocery.ts insertLineUnlessListed",
        },
        {
            form: "xact",
            key: "rate_limit:mcp:user-1",
            source: "src/db/rate-limits.ts",
        },
        {
            form: "xact",
            key: `oauth-tokens:${user}`,
            source: "src/db/tokens.ts lockMemberTokens",
        },
        {
            form: "xact",
            key: `recipe-version:${recipe}:${user}:${ingredient}`,
            source: "src/db/recipes.ts",
        },
        {
            form: "xact",
            key: `recipe-align:${recipe}`,
            source: "src/db/recipes.ts alignLockKey, exclusive in setBaseIngredient",
        },
        {
            form: "xact_shared",
            key: `recipe-align:${recipe}`,
            source: "src/db/recipes.ts alignLockKey, every reader and writer of a person's version",
        },
        {
            form: "xact",
            key: `plan-recipe:${HOUSEHOLD}`,
            source: "src/db/plans.ts",
        },
        {
            form: "xact",
            key: `plan-missing:${HOUSEHOLD}`,
            source: "src/db/plans.ts planTransaction",
        },
    ];
    const template = `parity_locks_${Date.now().toString(36)}`;
    await ensureTemplate(template, async () => {});
    const pg = await createTestDatabase({ template });
    const sql = new SQL(pg.url, { prepare: false, max: 1 });
    try {
        const hashed: {
            form: string;
            key: string;
            hash: string;
            source: string;
        }[] = [];
        for (const e of entries) {
            const [row] =
                (await sql`select hashtextextended(${e.key}, 0)::text as hash`) as {
                    hash: string;
                }[];
            hashed.push({ ...e, hash: row!.hash });
        }
        return {
            generated_by: "bun run parity:fixtures",
            note: "Both services take these locks on one Postgres, so the key and the hash must be the same string and bigint. xact: pg_advisory_xact_lock(hashtextextended(key, 0)); xact_shared: pg_advisory_xact_lock_shared(hashtextextended(key, 0)).",
            hashed,
            raw: [
                {
                    form: "xact_raw",
                    bigint: 7314002,
                    source: "src/db/login-sessions.ts SITE_SESSION_CAP_LOCK",
                    note: "pg_advisory_xact_lock(7314002), no hash",
                },
            ],
        };
    } finally {
        await sql.close();
        await pg.stop();
    }
}

function idempotencyFixtures() {
    const meal = {
        description: "Greek yogurt with honey",
        meal_type: "snack" as const,
        calories: 180,
        protein_g: 15,
        carbs_g: 24,
        fat_g: 4,
        notes: "parity",
    };
    const loggedAt = "2026-11-30T13:00:00.000Z";
    return {
        generated_by: "bun run parity:fixtures",
        note: "The recordings mask these keys (they hash a time); this is what pins their derivation. auto:<sha256 hex of the fields joined by NUL>; the import basis is the same digest without the time.",
        auto: [
            {
                user_id: OWNER,
                meal,
                logged_at: loggedAt,
                key: mealIdempotencyKey(OWNER, meal, loggedAt),
            },
            {
                user_id: OWNER,
                meal: { ...meal, item_digest: "items:eggs=2" },
                logged_at: loggedAt,
                key: mealIdempotencyKey(
                    OWNER,
                    { ...meal, item_digest: "items:eggs=2" },
                    loggedAt,
                ),
            },
        ],
        import_content_digest: [
            {
                user_id: OWNER,
                input: { ...meal, logged_at: loggedAt },
                digest: rowContentDigest(OWNER, {
                    ...meal,
                    logged_at: loggedAt,
                }),
            },
        ],
    };
}

function idFixtures() {
    // The id seam works in a parity run only (domain/parity-seams.ts).
    process.env[PARITY_RUN_ENV] = "1";
    process.env[PARITY_IDS_ENV] = "1";
    const calls = [0, 1, 7].map((call) => {
        setParityCall(call);
        return { call, ids: [newId(), newId(), newId()] };
    });
    delete process.env[PARITY_IDS_ENV];
    delete process.env[PARITY_RUN_ENV];
    return {
        generated_by: "bun run parity:fixtures",
        scheme: 'uuid5(namespace, "<call index>#<n>"), n counting the ids a call makes',
        namespace: PARITY_ID_NAMESPACE,
        namespace_is: 'uuid5(NAMESPACE_DNS, "parity.foodable.invalid")',
        check: uuid5(
            "6ba7b810-9dad-11d1-80b4-00c04fd430c8",
            "parity.foodable.invalid",
        ),
        calls,
    };
}

if (import.meta.main) {
    startParityRun("bun run parity:fixtures");
    write("passwords.json", await passwordFixtures());
    write("export_links.json", exportLinkFixtures());
    write("advisory_locks.json", await advisoryLockFixtures());
    write("idempotency_keys.json", idempotencyFixtures());
    write("ids.json", idFixtures());
    process.exit(0);
}
