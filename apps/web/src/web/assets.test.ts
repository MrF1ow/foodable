// The app's assets are assembled from three homes: public/app/ (its own
// stylesheets, with the include list in public/app/v2/), packages/widgets/src/
// shared/tokens.css (the one widget partial /app.css shares) and
// src/web/client/ (the browser scripts). These hold that
// every source is found where the assembler looks for it, whatever the sources
// say, so a UI edit never has to touch this file.
import { expect, test } from "bun:test";
import { INCLUDE_RE } from "../../../../packages/widgets/build.ts";
import {
    APP_CSS_DIR,
    APP_CSS_SOURCE,
    APP_JS_SOURCES,
    getAppCss,
    getAppJs,
} from "./assets.js";

const SERVER = `${import.meta.dir}/../..`;
const WIDGET_TOKENS = `${SERVER}/../../packages/widgets/src/shared/tokens.css`;

const read = (path: string): Promise<string> =>
    Bun.file(
        path.startsWith("./") ? `${SERVER}/${path.slice(2)}` : path,
    ).text();

const includes = (text: string): string[] =>
    [...text.matchAll(INCLUDE_RE)].map((m) => m[1]!);

/** The last non-blank line: placeholders sit near the top of a client file. */
const lastLine = (text: string): string =>
    text
        .trim()
        .split("\n")
        .filter((l) => l.trim() !== "")
        .at(-1)!;

test("/app.css inlines the widgets' token sheet and every partial its include list names, leaving no marker", async () => {
    const css = await getAppCss();
    expect(includes(css)).toEqual([]);
    expect(css).toContain(await read(WIDGET_TOKENS));
    const listed = includes(await read(APP_CSS_SOURCE));
    expect(listed).toContain("shared/tokens.css");
    expect(listed).toContain("tokens.css");
    expect(listed.some((rel) => rel.startsWith("../"))).toBe(true);
    for (const rel of listed) {
        if (rel.startsWith("shared/")) continue;
        const partial = await read(`${APP_CSS_DIR}/${rel}`);
        if (includes(partial).length === 0) expect(css, rel).toContain(partial);
    }
});

test("/app.css lists the shared base before the shell, so the shell wins every tie", async () => {
    const listed = includes(await read(APP_CSS_SOURCE));
    const at = (rel: string) => listed.indexOf(rel);
    for (const base of [
        "shared/tokens.css",
        "../base.css",
        "../form.css",
        "../table.css",
        "../seg.css",
        "../brand.css",
        "../motion.css",
        "legacy.css",
    ]) {
        expect(at(base), base).toBeGreaterThanOrEqual(0);
        expect(at(base), base).toBeLessThan(at("tokens.css"));
    }
    expect(listed.at(-1)).toBe("app-rules.css");
});

test("/app.js wraps every client source in its own function", async () => {
    const js = await getAppJs();
    for (const path of APP_JS_SOURCES) {
        expect(js, path).toContain(lastLine(await read(path)));
    }
    expect(js.split("(function () {\n").length - 1).toBeGreaterThanOrEqual(
        APP_JS_SOURCES.length,
    );
});
