// The web renders; the api owns the data. These text checks find a
// web file that reaches for a database anyway: Bun's SQL client however it is
// spelled or imported, a Postgres driver, DATABASE_URL however it is spelled,
// an environment read whose name is not a plain constant, a module outside
// apps/web/src that does any of that (the repo's Postgres helpers above all),
// a background job loop (a timer, a loop that sleeps, a cron, a worker), a
// process or a raw socket that could reach Postgres, a store interface for
// household data, or a test file or
// describe emptied of its tests. They are deliberately
// coarse: a perfect parser is not needed, only that each known way round them
// is caught (web-drain.test.ts has a fixture per evasion).

import ts from "typescript";
import { escapeRegExp } from "./naming";

export interface SourceFile {
    path: string;
    text: string;
}

/** Every extension Bun loads as a module: a check that globbed fewer would
 * miss a `.tsx` or `.mjs` file Bun runs all the same. */
export const MODULE_GLOB = "**/*.{ts,tsx,js,jsx,mts,cts,mjs,cjs}";
const MODULE_EXTENSIONS = [
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mts",
    ".cts",
    ".mjs",
    ".cjs",
];

/** Every module specifier a file imports, statically or dynamically. */
export function specifiers(text: string): string[] {
    const found: string[] = [];
    const rx =
        /(?:\bfrom\s*|\bimport\s*\(\s*|\bimport\s+|\brequire\s*\(\s*|mock\.module\(\s*)["'`]([^"'`]+)["'`]/g;
    for (const m of text.matchAll(rx)) found.push(m[1]!);
    return found;
}

/** Files that import a module of the removed TypeScript backend. */
export function backendImports(files: SourceFile[]): string[] {
    const out: string[] = [];
    for (const { path, text } of files) {
        for (const spec of specifiers(text)) {
            if (/(^|\/)(domain|db|mcp)\//.test(spec))
                out.push(`${path}: ${spec}`);
        }
    }
    return out;
}

const DRIVERS = new Set([
    "pg",
    "postgres",
    "@neondatabase/serverless",
    "pg-promise",
]);

/** The string an `export const NAME = "..."` (or `const`) gives NAME, in any
 * scanned file: an environment read keyed by such a constant is a plain name. */
function literalConstants(files: SourceFile[]): Map<string, string> {
    const out = new Map<string, string>();
    const rx = /\bconst\s+([A-Z][A-Z0-9_]*)\s*=\s*"([^"\\$`]*)"\s*;/g;
    for (const { text } of files) {
        for (const m of text.matchAll(rx)) out.set(m[1]!, m[2]!);
    }
    return out;
}

/** Files that open a database connection or read its URL. */
export function dataPathFindings(files: SourceFile[]): string[] {
    const constants = literalConstants(files);
    const out: string[] = [];
    for (const { path, text } of files) {
        const hit = (why: string) => out.push(`${path}: ${why}`);
        // The name, whole or in parts ("DATABASE" + "_URL"), or lower-cased.
        if (/DATABASE/.test(text) || /database_?url/i.test(text)) {
            hit("DATABASE_URL");
        }
        // Bun.sql, Bun.SQL, Bun["SQL"], globalThis.Bun.SQL, new Bun.SQL(...).
        if (/\bBun\s*(?:\?\.|\.)\s*(?:sql|SQL)\b/.test(text))
            hit("Bun.sql / Bun.SQL");
        if (/\bBun\s*\[\s*["'`](?:sql|SQL)["'`]\s*\]/.test(text))
            hit("Bun.sql / Bun.SQL");
        // const { SQL } = Bun, or under another name.
        if (
            /\{[^}]*\b(?:sql|SQL)\b[^}]*\}\s*=\s*(?:globalThis\s*\.\s*)?Bun\b/.test(
                text,
            )
        ) {
            hit("SQL from Bun");
        }
        // "bun" imported in a way that can reach SQL: SQL or sql by name (an alias
        // too), the whole module (namespace, default), or dynamically.
        for (const m of text.matchAll(
            /\bimport\s+(type\s+)?([^;]*?)\s*from\s*["']bun["']/g,
        )) {
            const clause = m[2]!.trim();
            if (m[1]) continue;
            if (!clause.startsWith("{") || /\b(?:sql|SQL)\b/.test(clause)) {
                hit(`import ${clause} from "bun"`);
            }
        }
        if (/\b(?:import|require)\s*\(\s*["'`]bun["'`]\s*\)/.test(text)) {
            hit('import("bun")');
        }
        for (const spec of specifiers(text)) {
            if (DRIVERS.has(spec)) hit(`Postgres driver "${spec}"`);
            // A process of any kind: psql or a pg_ tool is a database by
            // another door, and the web has no other process to start.
            if (spec === "child_process" || spec === "node:child_process") {
                hit(`"${spec}"`);
            }
        }
        // Bun's own process API naming a Postgres tool (a test may spawn
        // `bun` itself, which is fine).
        if (
            /\bBun\s*\.\s*(?:spawn(?:Sync)?\b|\$)/.test(text) &&
            /["'`\s](?:psql|pg_[a-z_]+|initdb|postgres)\b/.test(text)
        ) {
            hit("Bun.spawn of a Postgres tool");
        }
        // A raw socket: node:net or node:tls for more than an address check,
        // or Bun.connect.
        for (const m of text.matchAll(
            /\bimport\s+(type\s+)?([^;]*?)\s*from\s*["'](?:node:)?(?:net|tls)["']/g,
        )) {
            if (m[1]) continue;
            const clause = m[2]!.trim();
            const names = /^\{([^}]*)\}$/.exec(clause)?.[1];
            const onlyChecks =
                names !== undefined &&
                names
                    .split(",")
                    .map((n) => n.trim())
                    .filter((n) => n !== "")
                    .every((n) => /^(?:type\s+\w+|isIP(?:v4|v6)?)$/.test(n));
            if (!onlyChecks) hit(`a socket from "${clause}"`);
        }
        if (
            /\b(?:import|require)\s*\(\s*["'`](?:node:)?(?:net|tls)["'`]\s*\)/.test(
                text,
            )
        ) {
            hit("a socket module loaded at run time");
        }
        if (
            /\bBun\s*(?:\?\.|\.)\s*connect\b|\bBun\s*\[\s*["'`]connect/.test(
                text,
            )
        ) {
            hit("Bun.connect");
        }
        // process.env[...], Bun.env[...], import.meta.env[...]: only a constant
        // that is one plain string is a name we can read.
        for (const m of text.matchAll(
            /\b(?:process|Bun|import\.meta)\s*\.\s*env\s*\[\s*([^\]]*?)\s*\]/g,
        )) {
            const key = m[1]!;
            const literal = /^["']([^"'`$]*)["']$/.exec(key);
            if (literal) continue;
            if (/^[A-Z][A-Z0-9_]*$/.test(key) && constants.has(key)) continue;
            hit(`environment read by a computed name: ${key}`);
        }
        // The environment under another name, to index it out of sight.
        if (
            /(?:=|\(|,|:)\s*(?:globalThis\s*\.\s*)?(?:process|Bun|import\.meta)\s*\.\s*env\s*(?:[;,)}\]]|$)/m.test(
                text,
            )
        ) {
            hit("the environment under another name");
        }
        // The whole environment, to pick a name out of it.
        if (
            /\bObject\s*\.\s*(?:keys|values|entries)\s*\(\s*(?:process|Bun|import\.meta)\s*\.\s*env\b/.test(
                text,
            )
        ) {
            hit("the whole environment");
        }
    }
    return out;
}

/** Files that run a background job: a repeating timer, a `start…` loop, or a
 * function that arms a timeout to run itself again (a loop by any name). */
export function jobLoopFindings(files: SourceFile[]): string[] {
    const out: string[] = [];
    for (const { path, text } of files) {
        // setInterval by name anywhere but an import (the timers rule has
        // those): a call, or the global taken under another name.
        if (/\bsetInterval\b/.test(withoutImports(text))) {
            out.push(`${path}: setInterval`);
        }
        for (const spec of specifiers(text)) {
            if (TIMER_MODULES.has(spec)) out.push(`${path}: imports ${spec}`);
            if (spec === "worker_threads" || spec === "node:worker_threads") {
                out.push(`${path}: imports ${spec}`);
            }
        }
        if (/\bBun\s*(?:\?\.|\.)\s*cron\b|\bBun\s*\[\s*["'`]cron/.test(text)) {
            out.push(`${path}: Bun.cron`);
        }
        if (/\bnew\s+(?:Shared)?Worker\s*\(/.test(text)) {
            out.push(`${path}: a worker`);
        }
        for (const why of timedLoops(path, text)) out.push(`${path}: ${why}`);
        for (const m of text.matchAll(
            /\bexport\s+(?:async\s+)?function\s+(start[A-Z]\w*(?:Sweep|Purge|Runs?|Loop|Job|Jobs|Timer))\b/g,
        )) {
            out.push(`${path}: ${m[1]}`);
        }
        for (const name of selfArmingTimers(text)) {
            out.push(`${path}: ${name} sets a timeout to run itself again`);
        }
    }
    return out;
}

/** Node's timer modules: their setInterval and setTimeout under any name. */
const TIMER_MODULES = new Set([
    "timers",
    "node:timers",
    "timers/promises",
    "node:timers/promises",
]);

/** `text` without its static import declarations. */
function withoutImports(text: string): string {
    return text.replace(/\bimport\s[^;]*?\bfrom\s*["'][^"']*["']/g, "");
}

/** A call that waits on the clock, by the callee's text without spaces. */
const TIMER_WAIT =
    /^(?:Bun\.sleep(?:Sync)?|(?:globalThis\.)?set(?:Timeout|Interval|Immediate)|scheduler\.wait|sleep|delay|wait|pause)$/;

/**
 * Loops that run on the clock: a `while`, a `do` or a `for` with no condition
 * (`for (;;)`) whose body waits on a timer (`Bun.sleep`, a `setTimeout`
 * promise, a `sleep(…)`), and a `for await` over a call (an async iterator
 * that ticks; a `.scan(…)` of a glob is a list of files, not a clock).
 */
function timedLoops(path: string, text: string): string[] {
    const source = ts.createSourceFile(
        path,
        text,
        ts.ScriptTarget.Latest,
        true,
    );
    const out: string[] = [];
    const line = (n: ts.Node) =>
        source.getLineAndCharacterOfPosition(n.getStart(source)).line + 1;
    const waits = (node: ts.Node): boolean => {
        let found = false;
        const visit = (n: ts.Node): void => {
            if (found) return;
            if (
                ts.isCallExpression(n) &&
                TIMER_WAIT.test(
                    n.expression.getText(source).replace(/\s+/g, ""),
                )
            ) {
                found = true;
                return;
            }
            ts.forEachChild(n, visit);
        };
        visit(node);
        return found;
    };
    const visit = (n: ts.Node): void => {
        const endless =
            ts.isWhileStatement(n) ||
            ts.isDoStatement(n) ||
            (ts.isForStatement(n) &&
                (n.condition === undefined ||
                    n.condition.kind === ts.SyntaxKind.TrueKeyword));
        if (endless && waits(n.statement)) {
            out.push(`a loop that waits on a timer (line ${line(n)})`);
        } else if (
            ts.isForOfStatement(n) &&
            n.awaitModifier !== undefined &&
            ts.isCallExpression(n.expression) &&
            !/\.scan$/.test(n.expression.expression.getText(source))
        ) {
            out.push(
                `for await over an iterator that may tick (line ${line(n)})`,
            );
        }
        ts.forEachChild(n, visit);
    };
    visit(source);
    return out;
}

/** The functions whose own body passes them to `setTimeout` again, directly
 * (`setTimeout(tick, …)`) or through a wrapper (`setTimeout(() => tick(), …)`):
 * `function tick() {…}`, `const tick = async () => {…}`, a method `tick() {…}`. */
function selfArmingTimers(text: string): string[] {
    const found = new Set<string>();
    const named =
        /\bfunction\s*\*?\s*([A-Za-z_$][\w$]*)\s*\(|\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:function\b[^(]*\(|\([^)]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)|^\s*(?:async\s+)?([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*\{/gm;
    for (const m of text.matchAll(named)) {
        const name = (m[1] ?? m[2] ?? m[3])!;
        if (
            ["if", "for", "while", "switch", "catch", "function"].includes(name)
        ) {
            continue;
        }
        const body = bodyAt(text, m.index! + m[0].length - 1);
        const again = new RegExp(
            `\\bsetTimeout\\s*\\(\\s*(?:(?:this\\s*\\.\\s*)?${escapeRegExp(name)}\\b|(?:async\\s*)?(?:function\\s*\\([^)]*\\)|\\([^)]*\\)\\s*=>)\\s*\\{?[^}]*?\\b${escapeRegExp(name)}\\s*\\()`,
        );
        if (again.test(body.slice(1))) found.add(name);
    }
    return [...found];
}

/**
 * Files that import a module outside apps/web/src which opens a database or
 * reads its URL (any `dataPathFindings` hit), however many imports away, or
 * any of the repo's Postgres helpers (`scripts/lib/pg/**`) at all. `read`
 * gives a file's text by absolute path, or null when there is none; `webSrc`
 * is apps/web/src's absolute path and `repoRoot` the repo's. Modules inside
 * apps/web/src are left to the other checks, which scan them themselves.
 */
export function outsideImportFindings(
    files: SourceFile[],
    webSrc: string,
    repoRoot: string,
    read: (absolute: string) => string | null,
): string[] {
    const out: string[] = [];
    const pgHelpers = joinPath(repoRoot, "scripts/lib/pg") + "/";
    const verdicts = new Map<string, string | null>();
    // The reason a module outside apps/web/src reaches a database, or null.
    const reaches = (absolute: string, seen: Set<string>): string | null => {
        if (verdicts.has(absolute)) return verdicts.get(absolute)!;
        if (seen.has(absolute)) return null;
        seen.add(absolute);
        const rel = absolute.slice(repoRoot.length + 1);
        let why: string | null = null;
        if (absolute.startsWith(pgHelpers)) {
            why = `${rel} is a Postgres helper`;
        } else {
            const text = read(absolute) ?? "";
            const own = dataPathFindings([{ path: rel, text }]);
            if (own.length > 0) {
                why = own[0]!;
            } else {
                for (const spec of specifiers(text)) {
                    const next = resolveModule(absolute, spec, read);
                    if (next === null || next.startsWith(webSrc + "/"))
                        continue;
                    const deeper = reaches(next, seen);
                    if (deeper !== null) {
                        why = `${rel} imports ${deeper}`;
                        break;
                    }
                }
            }
        }
        verdicts.set(absolute, why);
        return why;
    };
    for (const { path, text } of files) {
        const from = joinPath(webSrc, path);
        for (const spec of specifiers(text)) {
            const target = resolveModule(from, spec, read);
            if (target === null || target.startsWith(webSrc + "/")) continue;
            const why = reaches(target, new Set());
            if (why !== null) out.push(`${path}: ${spec} (${why})`);
        }
    }
    return out;
}

/** `a` and `b` joined, `.` and `..` resolved (POSIX paths). */
function joinPath(a: string, b: string): string {
    const parts: string[] = [];
    for (const part of `${b.startsWith("/") ? "" : a}/${b}`.split("/")) {
        if (part === "" || part === ".") continue;
        if (part === "..") parts.pop();
        else parts.push(part);
    }
    return "/" + parts.join("/");
}

/** The file a relative or absolute specifier names from `from`, trying the
 * extensions Bun tries (`./x.js` may be `./x.ts`), or null for a package. */
function resolveModule(
    from: string,
    spec: string,
    read: (absolute: string) => string | null,
): string | null {
    if (!spec.startsWith(".") && !spec.startsWith("/")) return null;
    const dir = from.slice(0, from.lastIndexOf("/"));
    const base = joinPath(dir, spec.split(/[?#]/)[0]!);
    const stem = base.replace(/\.(?:[cm]?[jt]sx?)$/, "");
    const tries = [
        base,
        ...MODULE_EXTENSIONS.map((ext) => stem + ext),
        ...MODULE_EXTENSIONS.map((ext) => `${base}/index${ext}`),
    ];
    for (const t of tries) if (read(t) !== null) return t;
    // Not on disk: still where the import points (a helper may be deleted
    // later, but the import names it).
    return base;
}

const TEST_FILE = /\.test\.[cm]?[jt]sx?$/;
const TEST_NAMES = new Set(["test", "it"]);

/** The name a call is made through: `test`, `test.each(…)(…)` → `test`. */
function calleeRoot(node: ts.Expression): string | null {
    if (ts.isIdentifier(node)) return node.text;
    if (ts.isPropertyAccessExpression(node)) return calleeRoot(node.expression);
    if (ts.isCallExpression(node)) return calleeRoot(node.expression);
    return null;
}

function holdsTest(node: ts.Node): boolean {
    let found = false;
    const visit = (n: ts.Node): void => {
        if (found) return;
        if (
            ts.isCallExpression(n) &&
            TEST_NAMES.has(calleeRoot(n.expression) ?? "")
        ) {
            found = true;
            return;
        }
        ts.forEachChild(n, visit);
    };
    ts.forEachChild(node, visit);
    return found;
}

/**
 * Test files that pretend to cover something: a file with no test in it, and a
 * `describe` whose body holds no test (an emptied shell, or setup alone).
 */
export function hollowTestFindings(files: SourceFile[]): string[] {
    const out: string[] = [];
    for (const { path, text } of files) {
        if (!TEST_FILE.test(path)) continue;
        const source = ts.createSourceFile(
            path,
            text,
            ts.ScriptTarget.Latest,
            true,
        );
        if (!holdsTest(source)) {
            out.push(`${path} has no test`);
            continue;
        }
        const visit = (n: ts.Node): void => {
            if (
                ts.isCallExpression(n) &&
                calleeRoot(n.expression) === "describe" &&
                !holdsTest(n)
            ) {
                const title = n.arguments[0];
                const name =
                    title && ts.isStringLiteralLike(title) ? title.text : "?";
                out.push(`${path}: describe("${name}") holds no test`);
            }
            ts.forEachChild(n, visit);
        };
        ts.forEachChild(source, visit);
    }
    return out;
}

/** The `{ … }` body that starts at or after `from`, braces balanced. */
function bodyAt(text: string, from: number): string {
    const open = text.indexOf("{", from);
    if (open < 0) return "";
    let depth = 0;
    for (let i = open; i < text.length; i++) {
        if (text[i] === "{") depth++;
        else if (text[i] === "}" && --depth === 0)
            return text.slice(open, i + 1);
    }
    return text.slice(open);
}

/** A member that writes to storage: `insertFood(…): Promise<…>`, `deletePlan?(…)`,
 * `setAmount: (…) => Promise<…>`. A DOM fake's `setAttribute(…): void` is not one. */
const WRITE_MEMBER =
    /^\s*(?:readonly\s+)?(?:insert|update|upsert|delete|remove|save|set|add|clear|record|promote|lock|repoint|purge|create|apply|merge|write|put|move|rename|restore|dismiss|mark)[A-Z]\w*\??\s*(?:\(|:\s*\()[^;]*?Promise</m;

/**
 * Files that declare a store for household data, the shape the deleted
 * backend read and wrote through: a type, interface or class named `…Store`
 * with methods (`interface FoodsStore`), a `live…Store()` or `Memory…Store`,
 * or a type of any name with a member that writes (`insertFood(…)`). A plain
 * record named …Store (a grocery store: id, name, sections) and a read-only
 * type the web answers from the api's rows (`FoodReads`) are neither.
 */
export function storeFindings(files: SourceFile[]): string[] {
    const out: string[] = [];
    for (const { path, text } of files) {
        for (const m of text.matchAll(
            /\b(interface|type|class)\s+(\w+)\b[^{=;]*(?:=\s*)?/g,
        )) {
            const [, kind, name] = m;
            const body = bodyAt(text, m.index! + m[0].length - 1);
            const methods = /^\s*\w+\??\s*(?:\(|:\s*\()/m.test(body.slice(1));
            if (/Store$/.test(name!) && (kind === "class" || methods)) {
                out.push(`${path}: ${name}`);
            } else if (WRITE_MEMBER.test(body.slice(1))) {
                out.push(`${path}: ${name} (writes)`);
            }
        }
        for (const m of text.matchAll(
            /\bfunction\s+(live\w*Store|createMemory\w*Store)\b|\bclass\s+(Memory\w*)\b/g,
        )) {
            out.push(`${path}: ${m[1] ?? m[2]}`);
        }
    }
    return out;
}
