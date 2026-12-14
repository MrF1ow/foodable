// The additive-risk table is generated, then copied by hand into the api.
// The split moved the generated file to view/lib and left the generator
// writing src/domain, the tree that no longer exists. Re-running it would
// miss the module the app imports, and the api copy can drift from it.
import { describe, expect, test } from "bun:test";
import { join, resolve } from "node:path";

const SCRIPT_DIR = import.meta.dir;
const APP = resolve(SCRIPT_DIR, "..");
const REPO = resolve(APP, "..", "..");

const IMPORTED = join(APP, "src/view/lib/additive-risk.ts");
const API_SERVICE = join(
    REPO,
    "apps/api/foodable_api/domains/foods/service.py",
);

/** Where `gen-additive-risk.ts` writes, resolved from the script. */
export function generatorOutput(script: string): string | null {
    const match = /const OUT = `\$\{import\.meta\.dir\}(\/[^`]+)`/.exec(script);
    const rel = match?.[1];
    if (rel === undefined) return null;
    return resolve(SCRIPT_DIR, rel.slice(1));
}

/** `en:e<code>` → risk, from the generated TypeScript table. */
export function webAdditiveRisk(source: string): Record<string, string> {
    const out: Record<string, string> = {};
    for (const match of source.matchAll(
        /"(en:e[^"]+)": "(high|moderate|none)"/g,
    )) {
        out[match[1]!] = match[2]!;
    }
    return out;
}

/** The same map, from the api's `_ADDITIVE_*` strings. */
export function apiAdditiveRisk(source: string): Record<string, string> {
    const tier = (name: string, risk: string) => {
        const start = source.indexOf(`${name} =`);
        if (start < 0) {
            throw new Error(
                `${name} is not in foods/service.py. Keep the three _ADDITIVE_* strings, or teach apiAdditiveRisk the new shape.`,
            );
        }
        const rest = source.slice(start);
        const end = rest.search(/\n(?:_ADDITIVE_|ADDITIVE_RISK|def )/);
        const block = rest.slice(0, end < 0 ? undefined : end);
        const codes = [...block.matchAll(/"([^"]*)"/g)]
            .map((m) => m[1] ?? "")
            .join(" ");
        const out: Record<string, string> = {};
        for (const code of codes.split(/\s+/)) {
            if (code !== "") out[`en:e${code}`] = risk;
        }
        return out;
    };
    return {
        ...tier("_ADDITIVE_HIGH", "high"),
        ...tier("_ADDITIVE_MODERATE", "moderate"),
        ...tier("_ADDITIVE_NONE", "none"),
    };
}

/** Keys whose risk differs, or that only one table has. */
export function additiveDrift(
    web: Record<string, string>,
    api: Record<string, string>,
): string[] {
    const keys = new Set([...Object.keys(web), ...Object.keys(api)]);
    return [...keys]
        .sort()
        .filter((key) => web[key] !== api[key])
        .map(
            (key) =>
                `${key}: web ${web[key] ?? "missing"}, api ${api[key] ?? "missing"}`,
        );
}

describe("gen-additive-risk output", () => {
    test("writes the module the app imports, not the pre-split src/domain path", async () => {
        const script = await Bun.file(
            join(SCRIPT_DIR, "gen-additive-risk.ts"),
        ).text();
        const out = generatorOutput(script);
        expect(
            out,
            "Set OUT to `${import.meta.dir}/../src/view/lib/additive-risk.ts`. The app imports that file; src/domain/ was removed in the api split.",
        ).toBe(IMPORTED);
        expect(await Bun.file(IMPORTED).exists()).toBe(true);
    });

    test("the api's hand copy matches the generated table", async () => {
        const drift = additiveDrift(
            webAdditiveRisk(await Bun.file(IMPORTED).text()),
            apiAdditiveRisk(await Bun.file(API_SERVICE).text()),
        );
        expect(
            drift,
            "Update _ADDITIVE_HIGH, _ADDITIVE_MODERATE and _ADDITIVE_NONE in apps/api/foodable_api/domains/foods/service.py so they match apps/web/src/view/lib/additive-risk.ts.",
        ).toEqual([]);
    });

    test("a one-code drift is reported", () => {
        expect(
            additiveDrift(
                { "en:e122": "none" },
                { "en:e122": "high", "en:e155": "high" },
            ),
        ).toEqual([
            "en:e122: web none, api high",
            "en:e155: web missing, api high",
        ]);
    });
});
