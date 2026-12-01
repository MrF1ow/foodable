// Q75: a row a recording writes must get its id from newId(), not from a SQL
// default, whenever a reader breaks ties on it. Under the frozen clock every
// row one recording writes shares one created_at, so `order by created_at, id`
// is decided by the id alone, and a gen_random_uuid() default would order the
// same rows differently in two runs.
//
// The recorder reports a default id it meets ("default ids: …"), but only on a
// path a recorded call reaches. This scan covers the rest: every table a
// reader orders by `id` must have each `insert into <table> (<columns>)` in
// db/ name `id`. (Writers that go through insertReturning take their id from
// the row mapper, which is checked where the row is made.)
import { describe, expect, test } from "bun:test";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";

const DB = join(import.meta.dir, "..", "..", "src", "db");
const files = readdirSync(DB)
    .filter((f) => f.endsWith(".ts") && !/\.test\.ts$/.test(f))
    .map((f) => ({ name: f, text: readFileSync(join(DB, f), "utf8") }));

// A table is named in the source as a constant, `${tx.unsafe(RECIPE_PLANS)}`,
// or as a literal, `public.household_invites`.
const TABLE = String.raw`(\$\{\w+\.unsafe\(\w+\)\}|[\w.]+)`;

/** The tables some statement reads and orders by an id tie-break. */
function idOrderedTables(): Map<string, string[]> {
    const out = new Map<string, string[]>();
    for (const { name, text } of files) {
        // Each template literal is one statement.
        for (const statement of text.split("`")) {
            if (!/\border\s+by\b/i.test(statement)) continue;
            const order = /\border\s+by\s+([^;]*)/i.exec(statement);
            if (!order) continue;
            // The sort keys, without a parenthesised key ("(brand is null)"),
            // what closes the clause, or what follows it (limit, for update).
            let clause = order[1]!;
            for (let n = 0; n < 5; n++)
                clause = clause.replace(/\([^()]*\)/g, "");
            const keys = clause
                .split(")")[0]!
                .split(/\b(?:limit|offset|for)\b/i)[0]!
                .split(",")
                .map((k) => k.trim());
            if (!keys.some((k) => /^(\w+\.)?id(\s+(asc|desc))?$/i.test(k)))
                continue;
            const from = new RegExp(String.raw`\bfrom\s+${TABLE}`, "i").exec(
                statement,
            );
            if (!from) continue;
            (out.get(from[1]!) ?? out.set(from[1]!, []).get(from[1]!)!).push(
                name,
            );
        }
    }
    return out;
}

/** Every `insert into <table> (<columns>)` with its table and column names. */
function inserts() {
    const out: { file: string; table: string; columns: string[] }[] = [];
    for (const { name, text } of files) {
        const re = new RegExp(
            String.raw`insert\s+into\s+${TABLE}(?:\s+as\s+\w+)?\s*\(([^)]*)\)`,
            "gi",
        );
        for (const m of text.matchAll(re)) {
            let list = m[2]!;
            // A column list kept in a constant: `(${tx.unsafe(NOTIFICATION_COLS)}`.
            const named = /^\$\{\w+\.unsafe\((\w+)$/.exec(list.trim());
            if (named) {
                const def = new RegExp(
                    String.raw`const ${named[1]}\s*=\s*"([^"]*)"`,
                ).exec(text);
                list = def?.[1] ?? "";
            }
            out.push({
                file: name,
                table: m[1]!,
                columns: list.split(",").map((c) => c.trim()),
            });
        }
    }
    return out;
}

describe("a table read in id order has its id written by newId()", () => {
    test("the scan finds the tables it should", () => {
        const found = [...idOrderedTables().keys()].join(" ");
        for (const t of [
            "RECIPE_PLANS",
            "PLAN_RULES",
            "NOTIFICATIONS",
            "SHARE_LINKS",
            "GROCERY_LINES",
        ]) {
            expect(found).toContain(t);
        }
    });

    test("every column-listed insert into such a table names id", () => {
        const ordered = new Set(idOrderedTables().keys());
        const without = inserts().filter(
            (i) => ordered.has(i.table) && !i.columns.includes("id"),
        );
        expect(without.map((i) => `${i.file}: insert into ${i.table}`)).toEqual(
            [],
        );
    });

    test("the scan sees an insert that leaves the id to the default", () => {
        // The insert plans.ts used to have for a day moved off a repeat.
        const re = new RegExp(
            String.raw`insert\s+into\s+${TABLE}(?:\s+as\s+\w+)?\s*\(([^)]*)\)`,
            "i",
        );
        const m = re.exec(
            "insert into ${tx.unsafe(RECIPE_PLANS)} (\n household_id, recipe_id\n) values (",
        );
        expect(m?.[1]).toBe("${tx.unsafe(RECIPE_PLANS)}");
        expect(m?.[2]!.split(",").map((c) => c.trim())).not.toContain("id");
    });
});
