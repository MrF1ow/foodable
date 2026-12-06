import { describe, expect, test } from "bun:test";
import { FIXTURE_APP_CHROME_FLAGS } from "../../../test-support/chrome-flags.js";
import { APP_PATHS } from "../../route-map.js";
import {
    renderSettingsFlagsPage,
    SETTINGS_FLAGS_MARKER,
    type FlagRow,
} from "./settings-flags.js";
import { renderSettingsHomeV2Page } from "./settings-home.js";

const chrome = {
    theme: "dark" as const,
    flags: FIXTURE_APP_CHROME_FLAGS,
    identity: {
        viewerName: "Olive",
        viewerRole: "owner" as const,
        householdName: "Home",
        memberCount: 3,
    },
};

const FLAGS: FlagRow[] = [
    {
        name: "mcp-share-links",
        why: "Share links.",
        kind: "temporary",
        value: false,
        isSet: false,
        setByEnvironment: false,
    },
    {
        name: "off-lookups",
        why: "Open Food Facts lookups.",
        kind: "kill-switch",
        value: true,
        isSet: true,
        setByEnvironment: false,
    },
];

/** The rows of the page's lists: [title, href or null]. */
function rows(html: string): [string, string | null][] {
    return html
        .split('<li class="fd-item-row"')
        .slice(1)
        .map((row) => {
            const title =
                /class="fd-item-row__title"[^>]*>([^<]*)</.exec(row)?.[1] ?? "";
            const href = /^>\s*<a [^>]*href="([^"]+)"/.exec(row)?.[1] ?? null;
            return [title.replaceAll("&amp;", "&"), href];
        });
}

describe("Settings › Flags", () => {
    test("each flag is a switch that posts the value it should take, with why, kind and whether it is set", () => {
        const html = renderSettingsFlagsPage({ chrome, flags: FLAGS });
        expect(html).toContain(SETTINGS_FLAGS_MARKER);
        expect(html).toContain('<h1 class="fd-detail-bar__title">Flags</h1>');
        expect(html).toContain("Share links. · Temporary · Default");
        expect(html).toContain("Open Food Facts lookups. · Kill switch · Set");
        const forms = [
            ...html.matchAll(
                /<form [^>]*method="post" action="\/settings\/flags"[\s\S]*?<\/form>/g,
            ),
        ].map((m) => m[0]);
        expect(forms).toHaveLength(2);
        expect(forms[0]).toContain('name="name" value="mcp-share-links"');
        expect(forms[0]).toContain('name="value" value="1"');
        expect(forms[1]).toContain('name="name" value="off-lookups"');
        expect(forms[1]).toContain('name="value" value="0"');
    });

    // Council C321: a flag `FOODABLE_FLAGS` decides shows the value the app
    // uses, says the environment set it, and offers no switch that could not
    // change it (the owner's own row is kept as it was).
    test("a flag the environment decides shows its value, says so, and is held", () => {
        const html = renderSettingsFlagsPage({
            chrome,
            flags: [
                {
                    name: "off-lookups",
                    why: "Open Food Facts lookups.",
                    kind: "kill-switch",
                    value: true,
                    isSet: true,
                    setByEnvironment: true,
                },
            ],
        });
        expect(html).toContain(
            "Open Food Facts lookups. · Kill switch · Set by the environment (FOODABLE_FLAGS)",
        );
        const toggle = /<button [^>]*role="switch"[^>]*>/.exec(html)?.[0] ?? "";
        expect(toggle).toContain('aria-checked="true"');
        expect(toggle).toContain(" disabled");
        expect(toggle).toContain('aria-describedby="');
        expect(html).not.toContain('action="/settings/flags"');
    });

    test("a refused switch is said in place", () => {
        const html = renderSettingsFlagsPage({
            chrome,
            flags: FLAGS,
            error: "That flag does not exist.",
        });
        expect(html).toContain('role="alert"');
        expect(html).toContain("That flag does not exist.");
    });
});

describe("the Flags row on Settings home", () => {
    const view = { chrome, displayName: "Olive", email: "olive@example.test" };

    test("the owner, whom the api grants flags.manage, reaches Flags from Preferences", () => {
        const html = renderSettingsHomeV2Page({
            ...view,
            mayManageFlags: true,
        });
        const found = rows(html).filter(([title]) => title === "Flags");
        expect(found).toEqual([["Flags", APP_PATHS.settingsFlags]]);
        // In Preferences, after Notifications, as its siblings are.
        const titles = rows(html).map(([title]) => title);
        expect(titles.indexOf("Flags")).toBe(
            titles.indexOf("Notifications") + 1,
        );
    });

    test("anyone else sees no Flags row", () => {
        for (const mayManageFlags of [false, undefined]) {
            const html = renderSettingsHomeV2Page({ ...view, mayManageFlags });
            expect(html).not.toContain(`href="${APP_PATHS.settingsFlags}"`);
        }
    });
});
