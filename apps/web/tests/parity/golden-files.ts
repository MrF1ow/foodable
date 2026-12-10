// Where the recordings live and how a test reads them.
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";

export const REPO = join(import.meta.dir, "..", "..", "..", "..");
export const GOLDENS = join(REPO, "apps", "api", "tests", "parity", "goldens");

export function walk(dir: string): string[] {
    const out: string[] = [];
    for (const name of readdirSync(dir).sort()) {
        const path = join(dir, name);
        if (statSync(path).isDirectory()) out.push(...walk(path));
        else out.push(path);
    }
    return out;
}

export function json<T = unknown>(path: string): T {
    return JSON.parse(readFileSync(path, "utf8")) as T;
}
