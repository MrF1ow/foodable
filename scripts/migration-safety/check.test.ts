import { describe, expect, test } from "bun:test";
import { checkMigrations } from "./check.js";

const BASE_MIGRATION =
    "db/migrations/20261017180000_profile_nutrition_layout.sql";

async function fileContents(name: string): Promise<string> {
    return await Bun.file(`db/migrations/${name}`).text();
}

describe("checkMigrations", () => {
    test("modified migration is immutable only", () => {
        const findings = checkMigrations({
            changes: [{ status: "modified", path: BASE_MIGRATION }],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings).toHaveLength(1);
        expect(findings[0]?.rule).toBe("immutable");
        expect(findings[0]?.message).toContain("immutable:");
        expect(findings.some((f) => f.rule === "contract")).toBe(false);
    });

    test("deleted migration is immutable only", () => {
        const findings = checkMigrations({
            changes: [{ status: "deleted", path: BASE_MIGRATION }],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings).toHaveLength(1);
        expect(findings[0]?.rule).toBe("immutable");
    });

    test("renamed migration is immutable on previous path without contract", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "renamed",
                    path: "db/migrations/20261018120000_renamed.sql",
                    previousPath: BASE_MIGRATION,
                    contents: "select 1;",
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "immutable")).toBe(true);
        expect(findings.some((f) => f.rule === "contract")).toBe(false);
    });

    test("an unchanged move out of supabase/migrations is allowed", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "renamed",
                    path: BASE_MIGRATION,
                    previousPath:
                        "supabase/migrations/20261017180000_profile_nutrition_layout.sql",
                    similarity: 100,
                    contents: "drop table public.old;",
                },
            ],
            newestBaseTimestamp: "20261102120000",
        });
        expect(findings).toEqual([]);
    });

    test.each([
        ["an edited move", BASE_MIGRATION, 97],
        [
            "a move that renames the file",
            "db/migrations/20261017180000_other.sql",
            100,
        ],
        [
            "a move to another folder",
            "db/archive/20261017180000_profile_nutrition_layout.sql",
            100,
        ],
    ])(
        "%s out of supabase/migrations stays immutable",
        (_label, path, similarity) => {
            const previousPath =
                "supabase/migrations/20261017180000_profile_nutrition_layout.sql";
            const findings = checkMigrations({
                changes: [
                    {
                        status: "renamed",
                        path,
                        previousPath,
                        similarity,
                        contents: "select 1;",
                    },
                ],
                newestBaseTimestamp: "20261102120000",
            });
            expect(
                findings.some(
                    (f) => f.rule === "immutable" && f.path === previousPath,
                ),
            ).toBe(true);
        },
    );

    test("a new file under supabase/migrations fails the name rule", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "supabase/migrations/20261201120000_late.sql",
                    contents: "select 1;",
                },
            ],
            newestBaseTimestamp: "20261102120000",
        });
        expect(findings.map((f) => f.rule)).toEqual(["name"]);
    });

    test.each(["Create_x", "bad_name", "create-x"])(
        "a misnamed file (%s) gets the message that names the verb rule",
        (name) => {
            const findings = checkMigrations({
                changes: [
                    {
                        status: "added",
                        path: `db/migrations/20261201000000_${name}.sql`,
                        contents: "select 1;",
                    },
                ],
                newestBaseTimestamp: "20261128120000",
            });
            expect(findings.map((f) => f.rule)).toEqual(["name"]);
            expect(findings[0]?.message).toContain("<verb>_<object>");
            expect(findings[0]?.message).toContain(
                "create, add, backfill, drop, alter, rename",
            );
        },
    );

    test("bad filename yields name rule", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/bad_name.sql",
                    contents: "select 1;",
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "name")).toBe(true);
    });

    test.each([
        "create_site_sessions",
        "add_meal_servings",
        "backfill_users",
        "drop_profile_layout",
        "alter_meals_servings",
        "rename_food_kind",
    ])("a new file named <timestamp>_%s.sql passes the name rule", (name) => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: `db/migrations/20261201000000_${name}.sql`,
                    contents: "select 1;",
                },
            ],
            newestBaseTimestamp: "20261128120000",
        });
        expect(findings).toEqual([]);
    });

    test.each([
        "site_sessions",
        "update_site_sessions",
        "create",
        "create_",
        "createsite_sessions",
        "create__sessions",
        "creates_sessions",
        "fix_the_thing",
    ])("a new file named <timestamp>_%s.sql fails the name rule", (name) => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: `db/migrations/20261201000000_${name}.sql`,
                    contents: "select 1;",
                },
            ],
            newestBaseTimestamp: "20261128120000",
        });
        expect(findings.map((f) => f.rule)).toEqual(["name"]);
        expect(findings[0]?.message).toContain("<verb>_<object>");
        expect(findings[0]?.message).toContain(
            "create, add, backfill, drop, alter, rename",
        );
    });

    test("the name rule judges a renamed file's new name too", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "renamed",
                    path: "db/migrations/20261201000000_new_name.sql",
                    previousPath: BASE_MIGRATION,
                    similarity: 80,
                    contents: "select 1;",
                },
            ],
            newestBaseTimestamp: "20261128120000",
        });
        expect(findings.map((f) => f.rule).sort()).toEqual([
            "immutable",
            "name",
        ]);
    });

    test("files already on main keep their names: the rule only reads new ones", async () => {
        const onDisk = [...new Bun.Glob("*.sql").scanSync("db/migrations")];
        // Most of them predate the rule and would fail it as new files...
        const verb =
            /^\d{14}_(create|add|backfill|drop|alter|rename)_[a-z0-9_]+\.sql$/;
        expect(onDisk.filter((f) => !verb.test(f)).length).toBeGreaterThan(50);
        // ...so a run over a tree where none changed finds nothing, and one that
        // touches a grandfathered file reports only that it is immutable.
        expect(
            checkMigrations({
                changes: [],
                newestBaseTimestamp: "20261128120000",
            }),
        ).toEqual([]);
        for (const file of onDisk) {
            const findings = checkMigrations({
                changes: [
                    { status: "modified", path: `db/migrations/${file}` },
                ],
                newestBaseTimestamp: "20261128120000",
            });
            expect(findings.map((f) => f.rule)).toEqual(["immutable"]);
        }
    });

    test("timestamp equal to newest base is rejected", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261017180000_duplicate.sql",
                    contents: "select 1;",
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "timestamp")).toBe(true);
    });

    test("two new files with one timestamp are refused, naming the first", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/29990101000000_create_qa_two.sql",
                    contents: "select 2;",
                },
                {
                    status: "added",
                    path: "db/migrations/29990101000000_create_qa_one.sql",
                    contents: "select 1;",
                },
                {
                    status: "added",
                    path: "db/migrations/29990101000100_create_qa_three.sql",
                    contents: "select 3;",
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings).toHaveLength(1);
        expect(findings[0]).toMatchObject({
            rule: "duplicate",
            path: "db/migrations/29990101000000_create_qa_two.sql",
        });
        expect(findings[0]!.message).toContain(
            "db/migrations/29990101000000_create_qa_one.sql",
        );
    });

    test("a renamed file counts with an added one that has its timestamp", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/29990101000000_create_qa_one.sql",
                    contents: "select 1;",
                },
                {
                    status: "renamed",
                    previousPath: "db/migrations/20260101000000_create_old.sql",
                    path: "db/migrations/29990101000000_create_qa_two.sql",
                    similarity: 90,
                    contents: "select 2;",
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.map((f) => f.rule)).toContain("duplicate");
    });

    test("a new file with the timestamp of one already on main is refused", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261017180000_create_other.sql",
                    contents: "select 1;",
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.map((f) => f.rule)).toEqual(["timestamp"]);
    });

    test("later clean migration has no findings", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018120000_add_ok_column.sql",
                    contents: "select 1;",
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings).toHaveLength(0);
    });

    test("drop column without marker is contract", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018130000_drop_col.sql",
                    contents: "alter table public.foo drop column secret;",
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "contract")).toBe(true);
    });

    test("foodable contract comment with reason clears contract", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018130000_drop_col.sql",
                    contents:
                        "-- foodable:contract remove the unused secret\nalter table public.foo drop column secret;",
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "contract")).toBe(false);
    });

    test("foodable contract without reason still fails", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018130000_drop_col.sql",
                    contents:
                        "-- foodable:contract\nalter table public.foo drop column secret;",
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "contract")).toBe(true);
    });

    test("drop function is not contract", async () => {
        const contents = await fileContents(
            "20261004230100_drop_landing_stats.sql",
        );
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018140000_fn.sql",
                    contents,
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "contract")).toBe(false);
    });

    test("drop policy and drop trigger are not contract", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018140000_policy.sql",
                    contents: `
drop policy if exists p on public.foo;
drop trigger if exists t on public.foo;
`,
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "contract")).toBe(false);
    });

    test("create table with on delete cascade and enable rls is not contract", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018140000_cascade.sql",
                    contents: `
create table public.parent (id uuid primary key);
create table public.child (
    id uuid primary key,
    parent_id uuid references public.parent(id) on delete cascade
);
alter table public.parent enable row level security;
alter table public.child enable row level security;
`,
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "contract")).toBe(false);
        expect(findings.some((f) => f.rule === "rls")).toBe(false);
    });

    test("delete and update without where are contract", () => {
        for (const contents of [
            "delete from public.foo;",
            "update public.foo set x = 1;",
        ]) {
            const findings = checkMigrations({
                changes: [
                    {
                        status: "added",
                        path: "db/migrations/20261018150000_mut.sql",
                        contents,
                    },
                ],
                newestBaseTimestamp: "20261017180000",
            });
            expect(findings.some((f) => f.rule === "contract")).toBe(true);
        }
    });

    test("delete with where is not contract", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018150000_del.sql",
                    contents: "delete from public.foo where id = 1;",
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "contract")).toBe(false);
    });

    test("alter rename column, rename column shorthand, and rename constraint are contract", () => {
        const cases = [
            "alter table public.foo rename column old_name to new_name;",
            "alter table public.foo rename old_name to new_name;",
            "alter table public.foo rename constraint c to d;",
        ];
        for (const contents of cases) {
            const findings = checkMigrations({
                changes: [
                    {
                        status: "added",
                        path: "db/migrations/20261018160000_rename.sql",
                        contents,
                    },
                ],
                newestBaseTimestamp: "20261017180000",
            });
            expect(findings.some((f) => f.rule === "contract")).toBe(true);
        }
    });

    test("alter column type, rename to, truncate, set not null are contract", () => {
        const cases = [
            "alter table public.foo alter column x type text;",
            "alter table public.foo rename to bar;",
            "truncate public.foo;",
            "alter table public.foo alter column x set not null;",
        ];
        for (const contents of cases) {
            const findings = checkMigrations({
                changes: [
                    {
                        status: "added",
                        path: "db/migrations/20261018160000_ddl.sql",
                        contents,
                    },
                ],
                newestBaseTimestamp: "20261017180000",
            });
            expect(findings.some((f) => f.rule === "contract")).toBe(true);
        }
    });

    test("tagged dollar quote with digits hides drop column", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018170000_fn_tag.sql",
                    contents:
                        "create function f() as $fn1$ begin drop column secret; end $fn1$;",
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "contract")).toBe(false);
    });

    test("unclosed dollar quote hides trailing drop column", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018170000_unclosed.sql",
                    contents: "select 1; $$\n drop column secret",
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "contract")).toBe(false);
    });

    test("drop column outside dollar quote is still contract", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018170000_outside.sql",
                    contents:
                        "create function f() as $fn$ begin end $fn$; alter table public.foo drop column secret;",
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "contract")).toBe(true);
    });

    test("dollar-quoted delete with where is not contract", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018170000_fn.sql",
                    contents: `
create or replace function public.wipe() returns void language sql as $$
    delete from public.foo where id = 1;
$$;
`,
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "contract")).toBe(false);
    });

    test("quoted drop column string is not contract", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018180000_comment.sql",
                    contents: "select 'drop column secret';",
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "contract")).toBe(false);
    });

    test("create table without enable rls is rls", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018190000_tbl.sql",
                    contents: "create table public.new_thing (id int);",
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "rls")).toBe(true);
    });

    test("create table with enable rls is clean", () => {
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018190000_tbl.sql",
                    contents: `
create table public.new_thing (id int);
alter table public.new_thing enable row level security;
`,
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "rls")).toBe(false);
    });

    test("fixture drop_tool_analytics produces contract", async () => {
        const contents = await fileContents(
            "20261004230200_drop_tool_analytics_protocol_era.sql",
        );
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018200000_tool.sql",
                    contents,
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "contract")).toBe(true);
    });

    test("fixture drop_patreon_tokens produces contract", async () => {
        const contents = await fileContents(
            "20261004230000_drop_patreon_tokens.sql",
        );
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018210000_patreon.sql",
                    contents,
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "contract")).toBe(true);
    });

    test("fixture drop_landing_stats does not produce contract", async () => {
        const contents = await fileContents(
            "20261004230100_drop_landing_stats.sql",
        );
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018220000_landing.sql",
                    contents,
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "contract")).toBe(false);
    });

    test("fixture drop_bootstrap_join does not produce contract", async () => {
        const contents = await fileContents(
            "20260920142021_drop_bootstrap_join.sql",
        );
        const findings = checkMigrations({
            changes: [
                {
                    status: "added",
                    path: "db/migrations/20261018230000_bootstrap.sql",
                    contents,
                },
            ],
            newestBaseTimestamp: "20261017180000",
        });
        expect(findings.some((f) => f.rule === "contract")).toBe(false);
    });
});
