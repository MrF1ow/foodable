// Where the recordings live and how a test reads them.
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";

export const REPO = join(import.meta.dir, "..", "..", "..", "..");
export const GOLDENS = join(REPO, "apps", "api", "tests", "parity", "goldens");
export const PAGES_DIR = join(REPO, "apps", "server", "tests", "parity");

export function walk(dir: string): string[] {
    const out: string[] = [];
    for (const name of readdirSync(dir).sort()) {
        const path = join(dir, name);
        if (statSync(path).isDirectory()) out.push(...walk(path));
        else out.push(path);
    }
    return out;
}

/** Every file under `dir`, relative, with its text. */
export function readTree(dir: string): Map<string, string> {
    return new Map(
        walk(dir).map((p) => [relative(dir, p), readFileSync(p, "utf8")]),
    );
}

/** The paths that differ between two trees, and how. */
export function diffTrees(
    a: Map<string, string>,
    b: Map<string, string>,
): string[] {
    const out: string[] = [];
    for (const [path, text] of a) {
        if (!b.has(path)) out.push(`only in first: ${path}`);
        else if (b.get(path) !== text) out.push(`differs: ${path}`);
    }
    for (const path of b.keys()) {
        if (!a.has(path)) out.push(`only in second: ${path}`);
    }
    return out;
}

/**
 * A tree with every derived idempotency key's digest written `{{digest}}`. A
 * tool golden keeps the raw digest (normalize.ts `rawDigests`): it hashes the
 * row's time, so a recording at another instant has other digests and is
 * compared through this.
 */
export function maskDigests(tree: Map<string, string>): Map<string, string> {
    return new Map(
        [...tree].map(([path, text]) => [
            path,
            text.replace(
                /\b(auto|import):[0-9a-f]{64}/g,
                (_all, kind: string) => `${kind}:{{digest}}`,
            ),
        ]),
    );
}

export function json<T = unknown>(path: string): T {
    return JSON.parse(readFileSync(path, "utf8")) as T;
}
