// The flags the web renders with. The api evaluates every flag for the
// viewer (`GET /api/v1/me`, and the viewer embedded in each page view); the web
// keeps the names, scopes and each flag's fallback, for a context no api answer
// reached (a route a test mounts alone) and for the test fake. Pure: no database,
// no platform.

export type FlagScope = "ui" | "api";

type FlagKind = "temporary" | "kill-switch";

type FlagDef = {
    scopes: readonly FlagScope[];
    kind: FlagKind;
    fallback: boolean;
};

/** The flag registry's names, scopes and fallbacks; the api's registry is the source. */
export const FLAGS = {
    "recipe-link-reader": {
        scopes: ["api"],
        kind: "kill-switch",
        fallback: true,
    },
    "barcode-camera": {
        scopes: ["ui"],
        kind: "kill-switch",
        fallback: true,
    },
    "restock-runner": {
        scopes: ["api"],
        kind: "kill-switch",
        fallback: true,
    },
    "mcp-share-links": {
        scopes: ["ui", "api"],
        kind: "temporary",
        fallback: false,
    },
} as const satisfies Record<string, FlagDef>;

export type FlagName = keyof typeof FLAGS;

type CapitalizeFirst<S extends string> = S extends `${infer C}${infer Rest}`
    ? `${Uppercase<C>}${Rest}`
    : S;

type CamelCaseRest<S extends string> = S extends `${infer Head}-${infer Tail}`
    ? `${CapitalizeFirst<Head>}${CamelCaseRest<Tail>}`
    : CapitalizeFirst<S>;

export type ViewerFlags = {
    [
        K in FlagName as K extends `${infer Head}-${infer Tail}`
            ? `${Head}${CamelCaseRest<Tail>}`
            : K
    ]: boolean;
};

function camel(name: string): string {
    const [head, ...rest] = name.split("-");
    return (
        (head ?? "") +
        rest.map((p) => p.charAt(0).toUpperCase() + p.slice(1)).join("")
    );
}

export function flagKey(name: FlagName): keyof ViewerFlags & string {
    return camel(name) as keyof ViewerFlags & string;
}

export function isViewerFlagOn(flags: ViewerFlags, name: FlagName): boolean {
    return flags[flagKey(name)];
}

/** Every flag at its registry fallback. */
export function defaultViewerFlags(): ViewerFlags {
    const out: Record<string, boolean> = {};
    for (const [name, def] of Object.entries(FLAGS)) {
        out[camel(name)] = def.fallback;
    }
    return out as ViewerFlags;
}

/**
 * Dev-only routes: on for a local or test run (APP_ENV local, test or unset),
 * off in the deploy (APP_ENV=production, which the web image sets, or
 * NODE_ENV=production) and for an APP_ENV it does not know.
 */
export function isLocalDev(
    env: Record<string, string | undefined> = {
        NODE_ENV: process.env.NODE_ENV,
        APP_ENV: process.env.APP_ENV,
    },
): boolean {
    if (env.NODE_ENV === "production") return false;
    const appEnv = env.APP_ENV?.trim() || "local";
    return appEnv === "local" || appEnv === "test";
}
