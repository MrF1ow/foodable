// The chat widgets and the app's own assets, under the names the server has
// always imported them by. The widgets are assembled by packages/widgets/build.ts
// (the same bytes `bun run widgets:build` writes to its dist/ for the Python api);
// the app's stylesheets and bundles by src/web/assets.ts.

import {
    getWidgetHtml,
    WIDGET_TEMPLATES,
} from "../../../packages/widgets/build.ts";
import { warmAppAssets } from "./web/assets.js";

export {
    assembleSource,
    getWidgetHtml,
    minifyCss,
    minifyWidgetHtml,
    WIDGET_BUDGETS,
    WIDGET_TEMPLATES,
    widgetTemplateName,
} from "../../../packages/widgets/build.ts";
export {
    APP_CSS_SOURCE,
    APP_JS_SOURCES,
    APP_V2_CSS_DIR,
    APP_V2_CSS_SOURCE,
    APP_V2_JS_SOURCES,
    appScriptHref,
    appStylesheetHref,
    appV2ScriptHref,
    appV2StylesheetHref,
    getAppCss,
    getAppJs,
    getAppV2Css,
    getAppV2Js,
    getScannerWasm,
    getScannerZxingJs,
    resetScannerAssetsForTest,
    ScannerAssetsUnavailable,
    scannerWasmHref,
    scannerZxingScriptHref,
    warmScannerAssets,
} from "./web/assets.js";

// Assemble every widget, the app stylesheet and the app
// client bundle once, so a broken partial or marker fails fast at startup
// rather than on a client's first request.
export async function warmWidgets(): Promise<void> {
    await Promise.all([
        ...Object.keys(WIDGET_TEMPLATES).map((key) => getWidgetHtml(key)),
        warmAppAssets(),
    ]);
}
