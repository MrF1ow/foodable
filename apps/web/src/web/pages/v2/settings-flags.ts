import type { AppChromeBase } from "../../attention.js";
import { join, type Html } from "../../components/v2/html.js";
import { itemRow } from "../../components/v2/item-row.js";
import { listGroup } from "../../components/v2/list-group.js";
import { sectionHeader } from "../../components/v2/section-header.js";
import { APP_PATHS } from "../../route-map.js";
import { renderHouseholdLayout } from "./settings-household-layout.js";
import { settingsErrorBanner } from "./settings-shared.js";

/**
 * Settings › Flags: the owner switches the household's feature flags live (the
 * api evaluates them; a flag never set reads its fallback). One switch a flag,
 * each its own form posting the value it should take, back here with no toast.
 * A flag the deploy's `FOODABLE_FLAGS` decides shows the value the app uses and
 * is held, with "Set by the environment" in its subtitle.
 * Owner only, and admin, so it has no MCP twin.
 */
export const FLAGS_PATH = APP_PATHS.settingsFlags;

/** One flag as the api lists it. */
export type FlagRow = {
    name: string;
    /** Why the flag exists, in the registry's words. */
    why: string;
    kind: "temporary" | "kill-switch";
    value: boolean;
    /** Set by the owner; false means the fallback applies. */
    isSet: boolean;
    /**
     * Decided by the deploy's `FOODABLE_FLAGS` overlay, over the owner's row:
     * `value` is the overlay's, and the switch is held, since pressing it could
     * not change what the app does.
     */
    setByEnvironment: boolean;
};

export type SettingsFlagsView = {
    chrome: AppChromeBase;
    flags: readonly FlagRow[];
    error?: string;
};

/** The note a held switch's row says it with. */
export const SET_BY_ENVIRONMENT = "Set by the environment (FOODABLE_FLAGS)";

function subtitle(flag: FlagRow): string {
    const state = flag.setByEnvironment
        ? SET_BY_ENVIRONMENT
        : flag.isSet
          ? "Set"
          : "Default";
    const kind = flag.kind === "kill-switch" ? "Kill switch" : "Temporary";
    return flag.why ? `${flag.why} · ${kind} · ${state}` : `${kind} · ${state}`;
}

function flagRow(flag: FlagRow): Html {
    if (flag.setByEnvironment) {
        // Held in place, as the AI page's locked switches: drawn with the value
        // the app uses, nothing to press, the reason in the subtitle.
        return itemRow({
            id: `flag-${flag.name}`,
            title: flag.name,
            subtitle: subtitle(flag),
            trailing: {
                kind: "toggle",
                on: flag.value,
                label: flag.name,
                disabled: true,
            },
        });
    }
    return itemRow({
        title: flag.name,
        subtitle: subtitle(flag),
        trailing: {
            kind: "toggle",
            on: flag.value,
            label: flag.name,
            form: {
                action: FLAGS_PATH,
                fields: { name: flag.name, value: flag.value ? "0" : "1" },
            },
        },
    });
}

export function renderSettingsFlagsBody(view: SettingsFlagsView): string {
    return String(
        join([
            settingsErrorBanner(view.error),
            sectionHeader({ label: "Feature flags", rule: false }),
            listGroup({
                rows: view.flags.map(flagRow),
                label: "Feature flags",
                data: { "fd-flags": "" },
            }),
        ]),
    );
}

export function renderSettingsFlagsPage(view: SettingsFlagsView): string {
    return renderHouseholdLayout({
        chrome: view.chrome,
        page: "home",
        backHref: APP_PATHS.settings,
        title: "Flags",
        body: renderSettingsFlagsBody(view),
    });
}

export const SETTINGS_FLAGS_MARKER = "data-fd-flags";
