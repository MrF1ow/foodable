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

/**
 * Tools the api has that the TypeScript server never had: the recording, its
 * goldens and the call list hold none of them. The api's own tests pin them
 * (`apps/api/tests/support/parity_ported.py`, `API_ONLY_TOOLS`).
 */
export const API_ONLY_TOOLS: readonly string[] = [
    "log_recipe_for_people",
    "add_missing_to_groceries",
];

/**
 * Guarded tools the TypeScript server did not guard: only an edit that takes
 * something away (archiving a food, taking off an allergen or an alias) reaches
 * the guard, and the recording holds none of those. The api's own
 * `tests/core/test_guard.py` pins their refusals and undo.
 */
export const GUARDED_SINCE_RECORDING: readonly string[] = ["upsert_food"];

export function json<T = unknown>(path: string): T {
    return JSON.parse(readFileSync(path, "utf8")) as T;
}
