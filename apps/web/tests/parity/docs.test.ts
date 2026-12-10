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

    test("names the parity commands", () => {
        for (const script of ["parity:record", "parity:fixtures"]) {
            expect(scripts[script]).toBeDefined();
            expect(skill).toContain(script);
        }
    });
});

describe("the parity database's timezone", () => {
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

describe("the recording commands", () => {
    test("the commands that asked the TypeScript server refuse outright", () => {
        for (const file of [
            ["scripts", "parity", "record.ts"],
            ["scripts", "parity", "fixtures.ts"],
            ["apps", "web", "tests", "parity", "record.ts"],
        ]) {
            const text = read(...file);
            expect(text, file.join("/")).toContain("process.exit(2)");
        }
    });
});

describe("who may act for whom, in the README", () => {
    test("the README names the person rule and the oauth_mismatch refusal", () => {
        const readme = read("scripts", "parity", "README.md");
        expect(readme).toContain("## Who may act for whom");
        expect(readme).toContain("oauth_mismatch");
        expect(readme).toContain("`target_member`");
    });
});

describe("the delete switches and the role rules, in the README", () => {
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
        // The TS recorder went with the TS server; the api's replay of the goldens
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
