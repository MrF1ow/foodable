// The viewer's flags as the web reads them (Q16, Q17). Pure: no database, no api.
import { defaultViewerFlags, type ViewerFlags } from "./lib/flags.js";

function camel(name: string): string {
    const [head, ...rest] = name.split("-");
    return (
        (head ?? "") +
        rest.map((p) => p.charAt(0).toUpperCase() + p.slice(1)).join("")
    );
}

/**
 * The flags `GET /api/v1/me` evaluated (`{"mcp-share-links": true}`: its ui
 * and api scopes together) laid over `base`. The api sends every flag, so the
 * owner's Settings › Flags switch rules the areas still served from the TS
 * stores too; a flag it does not send keeps `base`'s value.
 */
export function viewerFlagsFromApi(
    ui: Readonly<Record<string, boolean>>,
    base: ViewerFlags = defaultViewerFlags(),
): ViewerFlags {
    const out: Record<string, boolean> = { ...base };
    for (const [name, value] of Object.entries(ui)) {
        if (typeof value === "boolean") out[camel(name)] = value;
    }
    return out as ViewerFlags;
}
