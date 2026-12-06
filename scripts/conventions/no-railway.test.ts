// No Railway lock-in in the code (Q10, Q77): the api, the web, the packages and
// the reference compose file run anywhere, so none of them names Railway. The
// one place that may is deploy/railway/, the Railway IaC file and its notes.
//
// A raw grep cannot be the check: the SSRF guard's tests may assert that a
// Railway private host is blocked, which is the guard doing its job. Those
// cases are allowed here by file and test name, and nothing else is.
import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";

const root = join(import.meta.dir, "../..");

/** Where a Railway reference is a lock-in: the code and the reference deploy. */
const SCANNED = /^(apps\/|packages\/|deploy\/compose\.yml$)/;

/**
 * The SSRF guard's blocked-host test cases that may name a Railway host, by
 * file and test name. Empty today: the api's guard blocks every `*.internal`
 * name, and its tests (apps/api/tests/core/test_safe_fetch.py) prove that with
 * metadata.google.internal, so no case names Railway.
 */
const SSRF_BLOCKED_HOST_CASES: Readonly<Record<string, string[]>> = {
    "apps/api/tests/core/test_safe_fetch.py": [],
};

function files(): string[] {
    const proc = Bun.spawnSync(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
        { cwd: root, stdout: "pipe", stderr: "pipe" },
    );
    if (proc.exitCode !== 0) throw new Error(proc.stderr.toString());
    return proc.stdout
        .toString()
        .split("\n")
        .filter((p) => p !== "" && SCANNED.test(p));
}

/** The test (Python `def test_…` or Bun `test("…"`) a line sits in, if any. */
function enclosingTest(lines: string[], index: number): string | null {
    for (let i = index; i >= 0; i--) {
        const line = lines[i]!;
        const py = /^\s*(?:async\s+)?def\s+(test_\w+)/.exec(line);
        if (py) return py[1]!;
        const ts =
            /^\s*(?:test|it)(?:\.each\([^)]*\))?\(\s*["'`](.+?)["'`]/.exec(
                line,
            );
        if (ts) return ts[1]!;
    }
    return null;
}

/** Every line under SCANNED that names Railway, as `path:line: text`. */
function railwayReferences(
    paths: readonly string[],
    read: (path: string) => string | null,
    allowed: Readonly<Record<string, string[]>> = SSRF_BLOCKED_HOST_CASES,
): string[] {
    const found: string[] = [];
    for (const path of paths) {
        const text = read(path);
        if (text === null) continue;
        const lines = text.split("\n");
        lines.forEach((line, i) => {
            if (!/railway/i.test(line)) return;
            const name = enclosingTest(lines, i);
            if (name !== null && (allowed[path] ?? []).includes(name)) return;
            found.push(`${path}:${i + 1}: ${line.trim()}`);
        });
    }
    return found;
}

function readText(path: string): string | null {
    let bytes: Buffer;
    try {
        bytes = readFileSync(join(root, path));
    } catch {
        // Deleted in the working tree but still in the index.
        return null;
    }
    // A binary file (an image, a font) cannot name anything.
    if (bytes.includes(0)) return null;
    return bytes.toString("utf8");
}

describe("no Railway reference outside deploy/railway/ (Q77)", () => {
    test("apps, packages and deploy/compose.yml never name Railway", () => {
        const paths = files();
        expect(paths.length).toBeGreaterThan(100);
        expect(railwayReferences(paths, readText)).toEqual([]);
    });

    test("the allowed SSRF cases are named, and each still exists", () => {
        for (const [path, names] of Object.entries(SSRF_BLOCKED_HOST_CASES)) {
            const text = readText(path);
            expect(text, `${path} is gone`).not.toBeNull();
            for (const name of names) {
                expect(text!, `${path} has no test ${name}`).toContain(name);
            }
        }
    });

    test("it finds a reference in code, a comment and a manifest", () => {
        const sources: Record<string, string> = {
            "apps/web/src/a.ts":
                "const id = process.env.RAILWAY_ENVIRONMENT_ID;",
            "apps/api/foodable_api/b.py": "# On Railway the edge sets it.",
            "packages/x/package.json":
                '{ "devDependencies": { "railway": "1" } }',
            "apps/web/src/clean.ts": "export const x = 1;",
        };
        expect(
            railwayReferences(Object.keys(sources), (p) => sources[p] ?? null),
        ).toEqual([
            "apps/web/src/a.ts:1: const id = process.env.RAILWAY_ENVIRONMENT_ID;",
            "apps/api/foodable_api/b.py:1: # On Railway the edge sets it.",
            'packages/x/package.json:1: { "devDependencies": { "railway": "1" } }',
        ]);
    });

    test("an allowed SSRF case passes, and only inside the test it names", () => {
        const path = "apps/api/tests/core/test_safe_fetch.py";
        const text = [
            "def test_blocks_private_hosts():",
            '    assert blocked("https://postgres.railway.internal/")',
            "",
            "def test_other():",
            '    fetch("https://x.railway.internal/")',
        ].join("\n");
        expect(
            railwayReferences([path], () => text, {
                [path]: ["test_blocks_private_hosts"],
            }),
        ).toEqual([`${path}:5: fetch("https://x.railway.internal/")`]);
    });
});
