// The parity docs say what the recordings cannot: which SQL escapes the clock
// seam, and which commands re-record them. These tests keep the docs honest.
import { describe, expect, test } from "bun:test";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { REPO } from "./golden-files.js";
import { fileURLToPath } from "node:url";

const read = (...path: string[]) => readFileSync(join(REPO, ...path), "utf8");

/**
 * The functions a migration pins to `search_path = ''` whose body calls
 * `now()`: `clock.sql` shadows `now()` in `public`, which such a function never
 * reads (its `now()` is `pg_catalog.now()`).
 */
function functionsThatEscapeTheClock(): string[] {
    const dir = join(REPO, "db", "migrations");
    const names = new Set<string>();
    for (const file of readdirSync(dir).filter((f) => f.endsWith(".sql"))) {
        const text = readFileSync(join(dir, file), "utf8");
        const re =
            /create\s+(?:or\s+replace\s+)?function\s+(?:public\.)?(\w+)\s*\([^$]*?\$\$([\s\S]*?)\$\$/gi;
        for (const m of text.matchAll(re)) {
            const header = text.slice(m.index, text.indexOf("$$", m.index));
            if (!/search_path\s*(=|to)\s*''/i.test(header)) continue;
            if (/\bnow\(\)/i.test(m[2]!)) names.add(m[1]!);
        }
    }
    return [...names].sort();
}

describe("the parity README", () => {
    const readme = read("scripts", "parity", "README.md");

    test("the scan finds the functions it should", () => {
        expect(functionsThatEscapeTheClock()).toContain(
            "rotate_household_mcp_token",
        );
    });

    test("names every SQL function that calls now() under search_path = '' (the clock seam cannot shadow it)", () => {
        expect(readme).toContain("search_path = ''");
        const unnamed = functionsThatEscapeTheClock().filter(
            (name) => !readme.includes(name),
        );
        expect(unnamed).toEqual([]);
    });
});

describe("the foodable-test skill", () => {
    const skill = read(".claude", "skills", "foodable-test", "SKILL.md");
    const scripts = (
        JSON.parse(read("package.json")) as { scripts: Record<string, string> }
    ).scripts;

    test("names the parity commands and what goldens-fresh costs", () => {
        for (const script of ["parity:record", "parity:pages"]) {
            expect(scripts[script]).toBeDefined();
            expect(skill).toContain(script);
        }
        expect(skill).toContain("goldens-fresh.test.ts");
    });

    test("tells the re-record to write elsewhere with --out, so the committed goldens are not overwritten", () => {
        expect(skill).toMatch(/parity:record.*--out "\$\(mktemp -d\)"/);
    });
});

describe("the parity database's timezone (C11)", () => {
    test("clock.sql and the harness pin it to UTC, and the README tells the Python replay to do the same", () => {
        const clock = read("scripts", "parity", "clock.sql");
        expect(clock).toMatch(/alter database %I set timezone = %L[^;]*'UTC'/);
        expect(clock).toContain("set timezone = 'UTC';");
        // A database copied from a template does not keep database settings.
        const harness = readFileSync(
            fileURLToPath(new URL("./database.ts", import.meta.url)),
            "utf8",
        );
        expect(harness).toMatch(
            /alter database %I set timezone = %L[^;]*'UTC'/,
        );
        const readme = read("scripts", "parity", "README.md");
        expect(readme).toContain("The Python replay must pin its database");
        expect(readme).toContain("alter database … set timezone = 'UTC'");
    });
});

describe("snapshot.ts (C19)", () => {
    const source = readFileSync(
        fileURLToPath(new URL("./snapshot.ts", import.meta.url)),
        "utf8",
    ).split("\n");

    test("every column or table it drops or masks has a one-line reason above it", () => {
        const bare = source
            .map((line, i) => ({ line, above: source[i - 1] ?? "" }))
            .filter(({ line }) => /^\s*when '\w+' then /.test(line))
            .filter(({ above }) => !/^\s*--\s+\S/.test(above))
            .map(({ line }) => line.trim().slice(0, 40));
        expect(bare).toEqual([]);
        // users.last_seen_at is dropped, and says why
        const users = source.findIndex((l) => l.includes("when 'users' then"));
        expect(source[users - 1]).toContain("stamped by the site middleware");
    });

    test("every table left out of every call's rows has a reason", () => {
        const start = source.findIndex((l) => l.startsWith("const EXCLUDED"));
        const end = source.findIndex((l, i) => i > start && l.startsWith("];"));
        let commented = false;
        const bare: string[] = [];
        for (const line of source.slice(start + 1, end)) {
            if (/^\s*\/\/\s+\S/.test(line)) commented = true;
            else if (/^\s*"\w+",?$/.test(line)) {
                if (!commented) bare.push(line.trim());
            } else commented = false;
        }
        expect(bare).toEqual([]);
    });
});

describe("the replay contract of the pages (C21)", () => {
    const readme = read("scripts", "parity", "README.md");
    const section = readme.slice(
        readme.indexOf("## Replaying the pages"),
        readme.indexOf("## The page queries"),
    );

    test("the README has the section, and it names the order a replay must keep", () => {
        expect(section.length).toBeGreaterThan(500);
        expect(section).toContain("One process, one database");
        expect(section).toContain(
            "`owner`, `admin`, `member`, `nohome`, `anon`",
        );
        expect(section).toContain("The viewer order");
        expect(section).toContain("The file order");
        expect(section).toContain("Assets last");
    });

    test("it says why a page depends on the ones before it: the asset ?v= hashes and the notification sync", () => {
        expect(section).toContain("?v=");
        expect(section).toContain("renderLoginPage");
        expect(section).toContain("authorize/valid");
        expect(section).toContain("notification sync");
        expect(section).toContain("mark");
        expect(section).toContain(".rows.json");
    });

    test("it says which of the two ways it took", () => {
        expect(section).toContain("**Decided:**");
    });

    test("the order it states is the order the recorder keeps", () => {
        const pagesRecord = readFileSync(
            fileURLToPath(new URL("./pages-record.ts", import.meta.url)),
            "utf8",
        );
        // viewers outermost, then the requests, sorted by file name
        expect(
            pagesRecord.indexOf("for (const viewer of PAGE_VIEWERS)"),
        ).toBeLessThan(
            pagesRecord.indexOf("for (const req of pageRequests())"),
        );
        expect(pagesRecord).toContain("a.file < b.file");
        // the assets after every page, in the flag-off run only
        expect(
            pagesRecord.indexOf("for (const viewer of PAGE_VIEWERS)"),
        ).toBeLessThan(pagesRecord.indexOf("if (!flagOn) {"));
    });
});

describe("the recording commands refuse a deploy-like shell (C25)", () => {
    const readme = read("scripts", "parity", "README.md");

    test("the README says where they run, naming both variables", () => {
        const where = readme.slice(
            readme.indexOf("## Where the commands run"),
            readme.indexOf("## Files"),
        );
        expect(where).toContain("NODE_ENV");
        expect(where).toContain("RAILWAY_ENVIRONMENT");
        expect(where).toContain("refuses to start");
    });

    test("every recorder starts by asking the guard", () => {
        for (const file of [
            ["scripts", "parity", "pages.ts"],
            ["apps", "web", "tests", "parity", "pages-record.ts"],
        ]) {
            expect(read(...file), file.join("/")).toContain("startParityRun(");
        }
    });

    test("the commands that asked the TypeScript server refuse outright (P18)", () => {
        for (const file of [
            ["scripts", "parity", "record.ts"],
            ["scripts", "parity", "fixtures.ts"],
            ["apps", "web", "tests", "parity", "record.ts"],
        ]) {
            const text = read(...file);
            expect(text, file.join("/")).toContain("process.exit(2)");
            expect(text, file.join("/")).not.toContain("startParityRun(");
        }
    });
});

describe("who may act for whom, in the README (C20)", () => {
    test("the README names the person rule and the oauth_mismatch refusal", () => {
        const readme = read("scripts", "parity", "README.md");
        expect(readme).toContain("## Who may act for whom");
        expect(readme).toContain("oauth_mismatch");
        expect(readme).toContain("`target_member`");
    });
});

describe("the delete switches and the role rules, in the README (C26, C27)", () => {
    const readme = read("scripts", "parity", "README.md");

    test("the delete switches: both, where each is stored, the SQL the replay runs, and what is recorded under Off", () => {
        const section = readme.slice(
            readme.indexOf("## The delete switches"),
            readme.indexOf("## Who may do what"),
        );
        expect(section.length).toBeGreaterThan(800);
        expect(section).toContain("agents.destructive_allowed");
        expect(section).toContain("agents_can_delete");
        expect(section).toContain('switches: { household: "off" }');
        expect(section).toContain('switches: { person: "on" }');
        expect(section).toContain("AGENT_ACTIONS_OFF_TEXT");
        expect(section).toContain("29 guarded tools");
        expect(section).toContain("household-off");
        expect(section).toContain("jsonb_set");
    });

    test("the role rules: the three places a tool asks, and that the list is derived from the source", () => {
        const section = readme.slice(readme.indexOf("## Who may do what"));
        expect(section).toContain("TOOL_ACTIONS");
        expect(section).toContain("requireCan");
        expect(section).toContain("callerManagerHouseholdId");
        expect(section).toContain("role-rules.ts");
        expect(section).toContain("lowest role");
    });

    test("the replay applies the switches before a call's first snapshot and puts them back after its last", () => {
        // The TS recorder went with P18; the api's replay of the goldens
        // (apps/api/tests/support/parity_replay.py) keeps the same order.
        const replay = read(
            "apps",
            "api",
            "tests",
            "support",
            "parity_replay.py",
        );
        const before = replay.indexOf("undo = self._switches(");
        const first = replay.indexOf("self.snapshots.snapshot()", before);
        const restore = replay.indexOf(
            "for statement, params in reversed(undo):",
        );
        const last = replay.lastIndexOf("self.snapshots.snapshot()", restore);
        expect(before).toBeGreaterThan(-1);
        expect(first).toBeGreaterThan(before);
        expect(restore).toBeGreaterThan(last);
    });
});
