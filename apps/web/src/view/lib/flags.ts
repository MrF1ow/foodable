// The flags the web renders with (Q16, Q17). The api evaluates every flag for the
// viewer (`GET /api/v1/me`, and the viewer embedded in each page view); the web
// keeps only the names and each flag's fallback, for a context no api answer
// reached (a route a test mounts alone). Pure: no database, no Railway.

type FlagKind = "temporary" | "kill-switch";

type FlagDef = { kind: FlagKind; fallback: boolean };

/** The flag registry's names and fallbacks; the api's registry is the source. */
export const FLAGS = {
    "off-lookups": { kind: "kill-switch", fallback: true },
    "recipe-link-reader": { kind: "kill-switch", fallback: true },
    "barcode-camera": { kind: "kill-switch", fallback: true },
    "restock-runner": { kind: "kill-switch", fallback: true },
    "mcp-share-links": { kind: "temporary", fallback: false },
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

/** Dev-only routes: not Railway production and not NODE_ENV=production (Docker self-host). */
export function isLocalDev(
    env: Record<string, string | undefined> = {
        NODE_ENV: process.env.NODE_ENV,
        RAILWAY_ENVIRONMENT_NAME: process.env.RAILWAY_ENVIRONMENT_NAME,
    },
): boolean {
    if (env.NODE_ENV === "production") return false;
    const name = env.RAILWAY_ENVIRONMENT_NAME?.trim();
    return (name ? name : "local") === "local";
}
