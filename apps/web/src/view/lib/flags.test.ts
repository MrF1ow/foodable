import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { meOf } from "../../test-support/fake-api.js";
import { FLAGS, isLocalDev, type FlagName } from "./flags.js";

// The dev-only routes (the component gallery) follow APP_ENV: on for a
// local or test run, off in the deploy, whatever platform runs it.
describe("isLocalDev", () => {
    test("is on for a local or test run, and when nothing is set", () => {
        expect(isLocalDev({})).toBe(true);
        expect(isLocalDev({ APP_ENV: "local" })).toBe(true);
        expect(isLocalDev({ APP_ENV: " test " })).toBe(true);
        expect(isLocalDev({ APP_ENV: "" })).toBe(true);
    });

    test("is off in production, by APP_ENV or by NODE_ENV", () => {
        expect(isLocalDev({ APP_ENV: "production" })).toBe(false);
        expect(isLocalDev({ NODE_ENV: "production" })).toBe(false);
        expect(isLocalDev({ APP_ENV: "local", NODE_ENV: "production" })).toBe(
            false,
        );
    });

    test("an APP_ENV it does not know is not a local run", () => {
        expect(isLocalDev({ APP_ENV: "staging" })).toBe(false);
    });
});

const API_FLAGS = join(
    import.meta.dir,
    "../../../../../apps/api/foodable_api/core/flags.py",
);

type ParsedApiFlag = {
    scopes: string[];
    kind: string;
    fallback: boolean;
};

/** Parse `FLAGS = MappingProxyType({ ... })` from `core/flags.py`. */
function apiFlags(source: string): Record<string, ParsedApiFlag> {
    const start = source.indexOf(
        "FLAGS: Mapping[str, Flag] = MappingProxyType(",
    );
    if (start < 0) {
        throw new Error(
            "FLAGS is not in core/flags.py. The web registry is copied from FLAGS there.",
        );
    }
    const end = source.indexOf("\n)", start);
    const block = source.slice(start, end);
    const entry =
        /"([a-z0-9-]+)":\s*Flag\(\s*frozenset\(\{([^}]*)\}\),\s*"([^"]+)",\s*"[^"]+",\s*(True|False),/g;
    const out: Record<string, ParsedApiFlag> = {};
    for (const match of block.matchAll(entry)) {
        const [, name, rawScopes, kind, rawFallback] = match;
        const scopes = [...rawScopes!.matchAll(/"([a-z]+)"/g)]
            .map((m) => m[1]!)
            .sort();
        out[name!] = {
            scopes,
            kind: kind!,
            fallback: rawFallback === "True",
        };
    }
    return out;
}

describe("one flag table", () => {
    test("the web's FLAGS matches the api's FLAGS", () => {
        const api = apiFlags(readFileSync(API_FLAGS, "utf8"));
        const webNames = Object.keys(FLAGS);
        const apiNames = Object.keys(api);
        const drift: string[] = [];

        for (const name of apiNames) {
            if (!Object.hasOwn(FLAGS, name)) {
                drift.push(`${name}: missing from web FLAGS`);
                continue;
            }
            const webDef = FLAGS[name as FlagName];
            const apiDef = api[name]!;
            const webScopes = [...webDef.scopes].sort();
            if (webScopes.join(",") !== apiDef.scopes.join(",")) {
                drift.push(
                    `${name}: scopes web=[${webScopes.join(",")}] api=[${apiDef.scopes.join(",")}]`,
                );
            }
            if (webDef.kind !== apiDef.kind) {
                drift.push(
                    `${name}: kind web=${webDef.kind} api=${apiDef.kind}`,
                );
            }
            if (webDef.fallback !== apiDef.fallback) {
                drift.push(
                    `${name}: fallback web=${webDef.fallback} api=${apiDef.fallback}`,
                );
            }
        }
        for (const name of webNames) {
            if (!Object.hasOwn(api, name)) {
                drift.push(
                    `${name}: extra in web FLAGS (not in core/flags.py)`,
                );
            }
        }

        expect(
            drift,
            "Keep FLAGS in apps/web/src/view/lib/flags.ts in step with FLAGS in apps/api/foodable_api/core/flags.py (names, scopes, kind, fallback). Do not special-case scopes in src/test-support/fake-api.ts.",
        ).toEqual([]);
    });

    test("apiFlags reads single-scope, dual-scope and boolean fallbacks", () => {
        const source = `
FLAGS: Mapping[str, Flag] = MappingProxyType(
    {
        "alpha": Flag(
            frozenset({"api"}),
            "kill-switch",
            "household",
            True,
            "First.",
        ),
        "beta-two": Flag(
            frozenset({"ui", "api"}),
            "temporary",
            "user",
            False,
            "Line one "
            "line two.",
        ),
    }
)
`;
        expect(apiFlags(source)).toEqual({
            alpha: { scopes: ["api"], kind: "kill-switch", fallback: true },
            "beta-two": {
                scopes: ["api", "ui"],
                kind: "temporary",
                fallback: false,
            },
        });
    });

    test("the test fake scopes ui and api flags from FLAGS, with no hardcoded list", () => {
        const me = meOf("user-1", { household: { id: "household-1" } });
        const api = apiFlags(readFileSync(API_FLAGS, "utf8"));
        const expectedUi = Object.fromEntries(
            Object.entries(api)
                .filter(([, def]) => def.scopes.includes("ui"))
                .map(([name, def]) => [name, def.fallback]),
        );
        const expectedApi = Object.fromEntries(
            Object.entries(api)
                .filter(([, def]) => def.scopes.includes("api"))
                .map(([name, def]) => [name, def.fallback]),
        );
        expect(me.flags.ui).toEqual(expectedUi);
        expect(me.flags.api).toEqual(expectedApi);

        const fakeSource = readFileSync(
            join(import.meta.dir, "../../test-support/fake-api.ts"),
            "utf8",
        );
        for (const name of Object.keys(api)) {
            expect(
                fakeSource,
                `fake-api.ts must derive ui/api scopes from FLAGS instead of hardcoding "${name}"`,
            ).not.toContain(`"${name}"`);
        }
    });
});
