/** Canonical household-app paths and legacy URL redirects (UI-1). */

export const APP_PATHS = {
    nutrition: "/",
    recipes: "/recipes",
    settings: "/settings",
    settingsAccount: "/settings/account",
    settingsTimezone: "/settings/account/timezone",
    settingsGoals: "/settings/goals",
    settingsSaved: "/settings/saved",
    settingsScore: "/settings/product-score",
    settingsAi: "/settings/ai-connections",
    settingsHelp: "/settings/help",
    settingsNotifications: "/settings/notifications",
    settingsFlags: "/settings/flags",
    notifications: "/notifications",
    createHousehold: "/create-household",
    share: "/share",
    kitchenFridge: "/kitchen/fridge",
    kitchenGroceries: "/kitchen/groceries",
    kitchenUsuals: "/kitchen/usuals",
    settingsHousehold: "/settings/household",
    settingsStores: "/settings/household/stores",
    settingsPlaces: "/settings/household/places",
    settingsUnits: "/settings/units",
    settingsNutrients: "/settings/nutrients",
    settingsHouseholdItems: "/settings/household/items",
    product: "/foods",
} as const;

/** Longest match first — segment-boundary prefixes only. */
export type LegacyPathMove = {
    from: string;
    to: string;
    /** Match `from` alone: its sub-paths are not moved with it. */
    exact?: true;
};

export const LEGACY_PATH_MOVES: readonly LegacyPathMove[] = [
    // The Dismissed notices list is gone: dismissing a notice has nothing to show.
    {
        from: "/settings/household/dismissed",
        to: APP_PATHS.settingsHousehold,
        exact: true,
    },
    // The old URL of the same list. Before `/household`, which would carry it
    // onto `/settings/household/dismissed`, itself legacy.
    {
        from: "/household/dismissed",
        to: APP_PATHS.settingsHousehold,
        exact: true,
    },
    // The Needs attention page is the inbox now. Its own POST (/dismiss) went
    // with it and answers 404 rather than moving, so only this path matches.
    { from: "/needs-attention", to: APP_PATHS.notifications, exact: true },
    { from: "/household/usual-products", to: APP_PATHS.kitchenUsuals },
    { from: "/settings/foods", to: APP_PATHS.settingsHouseholdItems },
    { from: "/fridge", to: APP_PATHS.kitchenFridge },
    { from: "/grocery", to: APP_PATHS.kitchenGroceries },
    { from: "/household", to: APP_PATHS.settingsHousehold },
];

function legacyPrefixMatch(pathname: string): LegacyPathMove | null {
    for (const move of LEGACY_PATH_MOVES) {
        if (pathname === move.from) return move;
        if (move.exact) {
            // `/needs-attention/` is the same page; `/needs-attention/dismiss` is not.
            if (pathname.replace(/\/+$/, "") === move.from) return move;
            continue;
        }
        if (pathname.startsWith(`${move.from}/`)) return move;
    }
    return null;
}

function isLegacyPathname(pathname: string): boolean {
    return legacyPrefixMatch(pathname) != null;
}

export function legacyRedirectTarget(pathWithQuery: string): string | null {
    const q = pathWithQuery.indexOf("?");
    const pathname = q >= 0 ? pathWithQuery.slice(0, q) : pathWithQuery;
    const query = q >= 0 ? pathWithQuery.slice(q) : "";
    const match = legacyPrefixMatch(pathname);
    if (!match) return null;
    // Routes are registered without a trailing slash, so `/fridge/` lands
    // on `/kitchen/fridge`, not on a 404.
    const rest = pathname.slice(match.from.length).replace(/\/+$/, "");
    const target = `${match.to}${rest}${query}`;
    const targetPath = target.includes("?")
        ? target.slice(0, target.indexOf("?"))
        : target;
    if (isLegacyPathname(targetPath)) return null;
    return target;
}

export function canonicalAppPath(pathWithQuery: string): string {
    return legacyRedirectTarget(pathWithQuery) ?? pathWithQuery;
}

const URL_ATTR = /\b(?:href|action|formaction)\s*=\s*("([^"]*)"|'([^']*)')/gi;
const DATA_ATTR = /\bdata-[a-z0-9_-]+\s*=\s*("([^"]*)"|'([^']*)')/gi;

function pathsInValue(value: string, out: Set<string>): void {
    const trimmed = value.trim();
    if (!trimmed.startsWith("/") || trimmed.startsWith("//")) return;
    const pathPart = trimmed.split(/[\s#]/, 1)[0] ?? trimmed;
    if (isLegacyPathname(pathPart.split("?")[0] ?? pathPart)) {
        out.add(pathPart);
    }
    const fromParam = /(?:^|[?&])from=([^&]*)/gi;
    let m: RegExpExecArray | null;
    while ((m = fromParam.exec(value)) !== null) {
        try {
            const decoded = decodeURIComponent(m[1] ?? "");
            if (decoded.startsWith("/")) {
                const legacy = legacyRedirectTarget(decoded);
                if (legacy) out.add(decoded);
            }
        } catch {
            /* ignore bad escape */
        }
    }
}

export function findLegacyLinks(html: string): string[] {
    const found = new Set<string>();
    for (const re of [URL_ATTR, DATA_ATTR]) {
        re.lastIndex = 0;
        let m: RegExpExecArray | null;
        while ((m = re.exec(html)) !== null) {
            const val = m[2] ?? m[3] ?? "";
            pathsInValue(val, found);
        }
    }
    return [...found].sort();
}
