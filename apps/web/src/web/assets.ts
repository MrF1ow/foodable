// The household web app's own assets: /app.css, /app.js and the lazy scanner
// chunk. Each is assembled once, hashed for its cache-busting
// href, and warmed at boot. The chat widgets are packages/widgets; their include
// resolver is the one these stylesheets use too.

import { fileURLToPath } from "node:url";
import { THEME_COLOR } from "@foodable/tokens";
import { TOASTS } from "../copy/toasts.js";
import {
    fromWidgetSrc,
    type IncludeResolver,
    resolveIncludes,
} from "../../../../packages/widgets/build.ts";

// The household web app's stylesheet, served at /app.css. Assembled from
// public/app/v2/app.css, the one include list in cascade order: the widgets'
// shared/tokens.css, the app-owned base files in public/app/, the brand layer,
// then the shell's own partials. Its @include markers resolve against
// public/app/v2/ (APP_CSS_DIR); `shared/…` is the widgets' src/ (the generated
// tokens partial is the only one it shares), and `../…` names public/app/. It
// is not minified. Cached like a widget and warmed at boot.
export const APP_CSS_DIR = "./public/app/v2";
export const APP_CSS_SOURCE = `${APP_CSS_DIR}/app.css`;
const APP_CSS_INCLUDES: IncludeResolver = (rel) =>
    rel.startsWith("shared/") ? fromWidgetSrc(rel) : `${APP_CSS_DIR}/${rel}`;
// Per instance by design: /app.css bytes and content hash; same on every instance after warmWidgets.
let appCss: string | undefined;
let appCssHash: string | undefined;

async function shortContentHash(text: string): Promise<string> {
    const digest = await crypto.subtle.digest(
        "SHA-256",
        new TextEncoder().encode(text),
    );
    return [...new Uint8Array(digest)]
        .map((b) => b.toString(16).padStart(2, "0"))
        .join("")
        .slice(0, 12);
}

export function appStylesheetHref(): string {
    return appCssHash ? `/app.css?v=${appCssHash}` : "/app.css";
}

export function appScriptHref(): string {
    return appJsHash ? `/app.js?v=${appJsHash}` : "/app.js";
}

export async function getAppCss(): Promise<string> {
    if (appCss !== undefined) return appCss;
    const file = Bun.file(APP_CSS_SOURCE);
    if (!(await file.exists())) {
        throw new Error(`app stylesheet source not found: ${APP_CSS_SOURCE}`);
    }
    appCss = await resolveIncludes(
        await file.text(),
        APP_CSS_SOURCE,
        [APP_CSS_SOURCE],
        APP_CSS_INCLUDES,
    );
    appCssHash = await shortContentHash(appCss);
    return appCss;
}

// The household web app's client bundle, served at /app.js: the Turbo bundle,
// then the shared primitives (shell, toast, modal code) and the shell's own
// files from client/v2/, in this order. Each file is plain browser JS with no
// imports; getAppJs wraps one IIFE per file so they cannot leak into each
// other. There is no second script: the Turbo bundle and every file run in
// one pass, in list order. Cached and warmed like getAppCss.
export const APP_JS_SOURCES = [
    "./src/web/client/shell.js",
    "./src/web/client/toast.js",
    "./src/web/client/copy-prompt.js",
    "./src/web/client/busy-submit.js",
    "./src/web/client/sw-register.js",
    "./src/web/client/v2/shell.js",
    "./src/web/client/v2/sheet.js",
    "./src/web/client/v2/menu.js",
    "./src/web/client/v2/stepper.js",
    "./src/web/client/v2/segmented.js",
    "./src/web/client/v2/chips.js",
    "./src/web/client/v2/swipe-rows.js",
    "./src/web/client/v2/scanner-pick.js",
    "./src/web/client/v2/scanner.js",
    "./src/web/client/v2/log-sheet.js",
    "./src/web/client/v2/recipes.js",
    "./src/web/client/v2/cook-sheet.js",
    "./src/web/client/v2/trends.js",
    "./src/web/client/v2/today.js",
    "./src/web/client/v2/kitchen.js",
    "./src/web/client/v2/select-mode.js",
    "./src/web/client/v2/stores.js",
    "./src/web/client/v2/share-link.js",
    "./src/web/client/v2/copy-address.js",
    "./src/web/client/v2/copy-yesterday.js",
    "./src/web/client/v2/avatar-upload.js",
    "./src/web/client/v2/avatar-fallback.js",
    "./src/web/client/v2/autosave.js",
] as const;
const TURBO_ENTRY = "./src/web/client/turbo-entry.ts";
// Per instance by design: /app.js bundle and hash; built once per process at boot.
let turboBundle: string | undefined;
let appJs: string | undefined;
let appJsHash: string | undefined;

async function getTurboBundle(): Promise<string> {
    if (turboBundle !== undefined) return turboBundle;
    const result = await Bun.build({
        entrypoints: [TURBO_ENTRY],
        format: "iife",
        minify: true,
        target: "browser",
    });
    if (!result.success) {
        throw new Error(
            `Turbo bundle failed: ${result.logs.map((l) => l.message).join("; ")}`,
        );
    }
    turboBundle = await result.outputs[0]!.text();
    return turboBundle;
}

export async function getAppJs(): Promise<string> {
    if (appJs !== undefined) return appJs;
    const parts: string[] = [await getTurboBundle()];
    for (const path of APP_JS_SOURCES) {
        const file = Bun.file(path);
        if (!(await file.exists())) {
            throw new Error(`app client source not found: ${path}`);
        }
        let src = (await file.text()).trim();
        if (path === "./src/web/client/shell.js") {
            src = src.replace(
                "const THEME_PAGE_BG = null;",
                () => `const THEME_PAGE_BG = ${JSON.stringify(THEME_COLOR)};`,
            );
        }
        if (path === "./src/web/client/toast.js") {
            src = src.replace(
                "const TOAST_CATALOG = null;",
                () => `const TOAST_CATALOG = ${JSON.stringify(TOASTS)};`,
            );
        }
        parts.push(`(function () {\n${src}\n})();`);
    }
    appJs = parts.join("\n");
    appJsHash = await shortContentHash(appJs);
    return appJs;
}

const SCANNER_ZXING_ENTRY = "./src/web/client/v2/scanner-zxing-entry.js";
const SCANNER_WASM_PKG = "zxing-wasm/reader/zxing_reader.wasm";
// Per instance by design: lazy decoder chunk and wasm; built once per process at boot.
let scannerZxingJs: string | undefined;
let scannerZxingJsHash: string | undefined;
let scannerWasmBytes: ArrayBuffer | undefined;
let scannerWasmHash: string | undefined;
let scannerAssetsUnavailable = false;
let scannerWarmFailureLogged = false;

export class ScannerAssetsUnavailable extends Error {
    constructor(message = "scanner assets unavailable") {
        super(message);
        this.name = "ScannerAssetsUnavailable";
    }
}

function scannerWasmPath(): string {
    return fileURLToPath(import.meta.resolve(SCANNER_WASM_PKG));
}

async function buildScannerZxingBundle(): Promise<string> {
    const result = await Bun.build({
        entrypoints: [SCANNER_ZXING_ENTRY],
        format: "iife",
        minify: true,
        target: "browser",
    });
    if (!result.success) {
        throw new Error(
            `scanner zxing bundle failed: ${result.logs.map((l) => l.message).join("; ")}`,
        );
    }
    return await result.outputs[0]!.text();
}

export async function getScannerZxingJs(): Promise<string> {
    if (scannerAssetsUnavailable) {
        throw new ScannerAssetsUnavailable();
    }
    if (scannerZxingJs !== undefined) return scannerZxingJs;
    try {
        scannerZxingJs = await buildScannerZxingBundle();
        scannerZxingJsHash = await shortContentHash(scannerZxingJs);
        return scannerZxingJs;
    } catch (err) {
        scannerAssetsUnavailable = true;
        throw err instanceof ScannerAssetsUnavailable
            ? err
            : new ScannerAssetsUnavailable(
                  err instanceof Error ? err.message : String(err),
              );
    }
}

export async function getScannerWasm(): Promise<ArrayBuffer> {
    if (scannerAssetsUnavailable) {
        throw new ScannerAssetsUnavailable();
    }
    if (scannerWasmBytes !== undefined) return scannerWasmBytes;
    try {
        const file = Bun.file(scannerWasmPath());
        if (!(await file.exists())) {
            throw new Error(
                `scanner wasm missing in zxing-wasm: ${SCANNER_WASM_PKG}`,
            );
        }
        scannerWasmBytes = await file.arrayBuffer();
        scannerWasmHash = await shortContentHash(
            new TextDecoder("latin1").decode(new Uint8Array(scannerWasmBytes)),
        );
        return scannerWasmBytes;
    } catch (err) {
        scannerAssetsUnavailable = true;
        throw err instanceof ScannerAssetsUnavailable
            ? err
            : new ScannerAssetsUnavailable(
                  err instanceof Error ? err.message : String(err),
              );
    }
}

/** Boot-time warm for the lazy scanner chunk; failures are non-fatal. */
export async function warmScannerAssets(): Promise<boolean> {
    if (scannerAssetsUnavailable) return false;
    try {
        await getScannerZxingJs();
        await getScannerWasm();
        return true;
    } catch (err) {
        scannerAssetsUnavailable = true;
        if (!scannerWarmFailureLogged) {
            scannerWarmFailureLogged = true;
            console.error(
                "Scanner assets unavailable; /app-v2-scanner.* will return 503:",
                err instanceof Error ? err.message : err,
            );
        }
        return false;
    }
}

/** Clears cached scanner asset state (tests only). */
export function resetScannerAssetsForTest(): void {
    scannerZxingJs = undefined;
    scannerZxingJsHash = undefined;
    scannerWasmBytes = undefined;
    scannerWasmHash = undefined;
    scannerAssetsUnavailable = false;
    scannerWarmFailureLogged = false;
}

export function scannerZxingScriptHref(): string {
    return scannerZxingJsHash
        ? `/app-v2-scanner.js?v=${scannerZxingJsHash}`
        : "/app-v2-scanner.js";
}

export function scannerWasmHref(): string {
    return scannerWasmHash
        ? `/app-v2-scanner.wasm?v=${scannerWasmHash}`
        : "/app-v2-scanner.wasm";
}
// Assemble the app stylesheets and client bundles once, so a broken partial
// fails fast at startup rather than on a client's first request.
export async function warmAppAssets(): Promise<void> {
    await Promise.all([getAppCss(), getAppJs(), warmScannerAssets()]);
}
