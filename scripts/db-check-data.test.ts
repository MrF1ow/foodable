import { afterAll, beforeAll, describe, expect, test } from "bun:test";
import { SQL } from "bun";
import {
    checkData,
    HOUSEHOLD_TABLES,
    OPERATIONAL_TABLES,
    parseArgs,
    renderReport,
    resolveUrl,
    VOLATILE_COLUMNS,
} from "./db-check-data.ts";
import {
    createMigratedDatabase,
    DB_SETUP_TIMEOUT_MS,
    prepareMigratedTemplate,
} from "./lib/pg/migrated.js";
import { findPgBin, type TempPostgres } from "./lib/pg/pg-temp.js";

// md5 of no rows at all: the empty string's.
const EMPTY_MD5 = "d41d8cd98f00b204e9800998ecf8427e";

describe("parseArgs", () => {
    test("takes the database URL", () => {
        expect(parseArgs(["--url", "postgres://h/db"])).toEqual({
            url: "postgres://h/db",
        });
        expect(parseArgs(["--url=postgres://h/db"])).toEqual({
            url: "postgres://h/db",
        });
    });

    test("needs a URL, and says so without echoing anything", () => {
        expect(() => parseArgs([])).toThrow("--url");
        expect(() => parseArgs(["--url"])).toThrow("needs a value");
        expect(() => parseArgs(["--url", "--x"])).toThrow("needs a value");
        expect(() => parseArgs(["postgres://u:secret@h/db"])).toThrow(
            "unknown argument",
        );
        expect(() => parseArgs(["postgres://u:secret@h/db"])).not.toThrow(
            "secret",
        );
    });
});

describe("resolveUrl", () => {
    test("a URL is used as given, and stdin is not read", async () => {
        let read = false;
        const stdin = async () => {
            read = true;
            return "";
        };
        expect(await resolveUrl("postgres://h/db", stdin)).toBe(
            "postgres://h/db",
        );
        expect(read).toBe(false);
    });

    test("- reads it from stdin, so it is in no argument list or shell echo", async () => {
        expect(
            await resolveUrl("-", async () => "  postgres://u:pw@h/db\n"),
        ).toBe("postgres://u:pw@h/db");
        expect(resolveUrl("-", async () => "\n")).rejects.toThrow("stdin");
    });
});

test("the report is stable JSON, tables in name order", () => {
    expect(
        renderReport({
            meals: { rows: 2, md5: "b" },
            foods: { rows: 1, md5: "a" },
        }),
    ).toBe(
        `{\n  "foods": {\n    "rows": 1,\n    "md5": "a"\n  },\n  "meals": {\n    "rows": 2,\n    "md5": "b"\n  }\n}\n`,
    );
});

const pgAvailable = !!(await findPgBin());

describe.skipIf(!pgAvailable)("checkData on a migrated database", () => {
    let db: TempPostgres;
    let sql: SQL;
    let mealId: string;
    let userId: string;

    beforeAll(async () => {
        await prepareMigratedTemplate();
        db = await createMigratedDatabase();
        sql = new SQL(db.url, { prepare: false, max: 1 });
        userId = crypto.randomUUID();
        mealId = crypto.randomUUID();
        await sql`
            insert into public.users (id, email, password_hash, created_at)
            values (${userId}, ${"check-data@example.com"}, ${"$2a$10$abcdefghijklmnopqrstuuABCDEFGHIJKLMNOPQRSTUVWXYZ012"}, now())
        `;
        await sql`
            insert into public.meals (id, user_id, logged_at, meal_type, description, calories, protein_g)
            values (${mealId}, ${userId}, now(), ${"lunch"}, ${"Check meal"}, ${500}, ${12.25})
        `;
    }, DB_SETUP_TIMEOUT_MS);

    afterAll(async () => {
        await sql?.close();
        await db?.stop();
    });

    async function schemaTables(): Promise<string[]> {
        return (
            await sql`
                select c.relname as name
                from pg_class c
                join pg_namespace n on n.oid = c.relnamespace
                where n.nspname = 'public' and c.relkind in ('r', 'p')
                order by 1
            `
        ).map((r: { name: string }) => r.name);
    }

    test("every public table is household data or named operational, never both and never neither", async () => {
        const tables = await schemaTables();
        const household = new Set(HOUSEHOLD_TABLES);
        const operational = new Set(OPERATIONAL_TABLES);
        // A new table fails here until it is put on one of the two lists.
        expect(
            tables.filter((t) => !household.has(t) && !operational.has(t)),
        ).toEqual([]);
        expect(HOUSEHOLD_TABLES.filter((t) => operational.has(t))).toEqual([]);
        // And neither list names a table the schema no longer has.
        expect(
            [...HOUSEHOLD_TABLES, ...OPERATIONAL_TABLES]
                .filter((t) => !tables.includes(t))
                .sort(),
        ).toEqual([]);
    });

    test("reports the household tables, and a table on neither list too, so it fails closed", async () => {
        expect(Object.keys(await checkData(sql))).toEqual(
            [...HOUSEHOLD_TABLES].sort(),
        );
        await sql`create table public.zz_unlisted (id int primary key)`;
        try {
            expect(Object.keys(await checkData(sql))).toContain("zz_unlisted");
        } finally {
            await sql`drop table public.zz_unlisted`;
        }
    });

    test("a table dropped between two reports leaves only its own entry different", async () => {
        await sql`create table public.zz_dropped (id int primary key)`;
        await sql`insert into public.zz_dropped values (1)`;
        const before = await checkData(sql);
        await sql`drop table public.zz_dropped`;
        const after = await checkData(sql);
        expect(before.zz_dropped).toMatchObject({ rows: 1 });
        expect(Object.keys(before).filter((t) => !(t in after))).toEqual([
            "zz_dropped",
        ]);
        expect(Object.keys(after).filter((t) => !(t in before))).toEqual([]);
        // Every table both sides still have reads the same.
        for (const table of Object.keys(after)) {
            expect(after[table]).toEqual(before[table]!);
        }
    });

    test("an operational table moving leaves the report as it was", async () => {
        const before = await checkData(sql);
        await sql`
            insert into public.rate_limit_buckets (key, window_start, count)
            values (${"auth:203.0.113.9"}, now(), 1)
        `;
        expect(await checkData(sql)).toEqual(before);
    });

    test("a recipe draft and its rows are left out, since the draft sweep deletes them on its own", async () => {
        const householdId = crypto.randomUUID();
        await sql`insert into public.households (id, name, created_at) values (${householdId}, ${"Drafts"}, now())`;
        const before = await checkData(sql);
        const recipeId = crypto.randomUUID();
        await sql`
            insert into public.recipes (id, household_id, creator_id, name, yield_portions, verification)
            values (${recipeId}, ${householdId}, ${userId}, ${"Imported"}, 2, 'unverified')
        `;
        await sql`
            insert into public.recipe_imports (recipe_id, household_id, source_kind, source_text, source_text_origin)
            values (${recipeId}, ${householdId}, 'text', ${"2 cups flour"}, 'pasted')
        `;
        expect(await checkData(sql)).toEqual(before);

        // Saved, it is household data like any other recipe.
        await sql`update public.recipes set verification = 'verified' where id = ${recipeId}`;
        const saved = await checkData(sql);
        const moved = Object.keys(saved).filter(
            (t) => saved[t]!.md5 !== before[t]!.md5,
        );
        expect(moved).toEqual(["recipe_imports", "recipes"]);
    });

    test("counts rows, and an empty table hashes as no rows", async () => {
        const report = await checkData(sql);
        expect(report.users).toMatchObject({ rows: 1 });
        expect(report.meals).toMatchObject({ rows: 1 });
        expect(report.meals!.md5).toMatch(/^[0-9a-f]{32}$/);
        expect(report.meals!.md5).not.toBe(EMPTY_MD5);
        expect(report.water_log).toEqual({ rows: 0, md5: EMPTY_MD5 });
    });

    test("two runs in a row give the same report", async () => {
        expect(renderReport(await checkData(sql))).toBe(
            renderReport(await checkData(sql)),
        );
    });

    test("a new row moves it, a session or a flag switch does not, and a changed meal moves only meals", async () => {
        const before = await checkData(sql);

        const householdId = crypto.randomUUID();
        await sql`insert into public.households (id, name, created_at) values (${householdId}, ${"Check"}, now())`;
        const withHousehold = await checkData(sql);
        expect(withHousehold.households!.rows).toBe(
            before.households!.rows + 1,
        );

        // A sign-in and an owner's flag switch: neither is household data.
        await sql`
            insert into public.site_sessions (id, user_id, expires_at)
            values (${"session-" + crypto.randomUUID()}, ${userId}, now() + interval '1 day')
        `;
        await sql`
            insert into public.feature_flag_values (household_id, name, value)
            values (${householdId}, ${"barcode-camera"}, ${"false"}::jsonb)
        `;
        expect(await checkData(sql)).toEqual(withHousehold);

        await sql`update public.meals set description = description || ' (edited)' where id = ${mealId}`;
        const after = await checkData(sql);
        expect(after.meals!.rows).toBe(withHousehold.meals!.rows);
        expect(after.meals!.md5).not.toBe(withHousehold.meals!.md5);
        const moved = Object.keys(after).filter(
            (t) => after[t]!.md5 !== withHousehold[t]!.md5,
        );
        expect(moved).toEqual(["meals"]);
    });

    // A signed-in request stamps users.last_seen_at (at most once
    // an hour), so step 9's sign-in between the cutover's two snapshots must
    // not read as household data changing; every other users column still does.
    test("a users.last_seen_at stamp leaves the report as it was, and any other users column moves users", async () => {
        expect(VOLATILE_COLUMNS).toEqual({ users: ["last_seen_at"] });
        const before = await checkData(sql);
        await sql`update public.users set last_seen_at = now() - interval '2 hours' where id = ${userId}`;
        expect(await checkData(sql)).toEqual(before);
        await sql`update public.users set last_seen_at = null where id = ${userId}`;
        expect(await checkData(sql)).toEqual(before);

        await sql`update public.users set email = ${"check-data-2@example.com"} where id = ${userId}`;
        const changed = await checkData(sql);
        const moved = Object.keys(changed).filter(
            (t) => changed[t]!.md5 !== before[t]!.md5,
        );
        expect(moved).toEqual(["users"]);
        expect(changed.users!.rows).toBe(before.users!.rows);
        await sql`update public.users set email = ${"check-data@example.com"} where id = ${userId}`;
        expect(await checkData(sql)).toEqual(before);
    });

    test("every volatile column names a household table's real column", async () => {
        for (const [table, columns] of Object.entries(VOLATILE_COLUMNS)) {
            expect(HOUSEHOLD_TABLES).toContain(table);
            const real = (
                await sql`
                    select column_name from information_schema.columns
                    where table_schema = 'public' and table_name = ${table}
                `
            ).map((r: { column_name: string }) => r.column_name);
            for (const column of columns) expect(real).toContain(column);
        }
    });

    // A role row level security binds (foodable_app, the services'
    // DATABASE_APP_URL) reads every table as empty, so two snapshots would
    // diff empty whatever changed. The check refuses such a role.
    test("refuses a role that row level security binds, and reads as one that bypasses it", async () => {
        const role = `check_reader_${crypto.randomUUID().replaceAll("-", "").slice(0, 12)}`;
        await sql.unsafe(`create role ${role} login nosuperuser nobypassrls`);
        await sql.unsafe(`grant usage on schema public to ${role}`);
        await sql.unsafe(
            `grant select on all tables in schema public to ${role}`,
        );
        // Row level security on: what the role sees depends on the policies.
        expect(
            (
                await sql`select relrowsecurity from pg_class where oid = 'public.households'::regclass`
            )[0].relrowsecurity,
        ).toBe(true);
        const url = new URL(db.url);
        url.username = role;
        const bound = new SQL(url.toString(), { prepare: false, max: 1 });
        try {
            await expect(checkData(bound)).rejects.toThrow(
                /^db:check-data refuses .*row level security/,
            );
            await sql.unsafe(`alter role ${role} bypassrls`);
            expect(await checkData(bound)).toEqual(await checkData(sql));
        } finally {
            await bound.close();
            await sql.unsafe(`drop owned by ${role}`);
            await sql.unsafe(`drop role ${role}`);
        }
    });

    test("reads the same rows whatever the session's time zone and date style", async () => {
        const plain = renderReport(await checkData(sql));
        await sql`set timezone = 'Pacific/Chatham'`;
        await sql`set datestyle = 'SQL, DMY'`;
        await sql`set extra_float_digits = 0`;
        try {
            expect(renderReport(await checkData(sql))).toBe(plain);
        } finally {
            await sql`reset timezone`;
            await sql`reset datestyle`;
            await sql`reset extra_float_digits`;
        }
    });
});
