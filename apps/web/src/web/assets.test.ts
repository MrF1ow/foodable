// The app's assets are assembled from three homes: public/app/ (its own
// stylesheets), packages/widgets/src/shared/tokens.css (the one widget partial
// /app.css shares) and src/web/client/ (the browser scripts). These hold that
// every source is found where the assembler looks for it, whatever the sources
// say, so a UI edit never has to touch this file.
import { expect, test } from "bun:test";
import { INCLUDE_RE } from "../../../../packages/widgets/build.ts";
import {
    APP_CSS_SOURCE,
    APP_JS_SOURCES,
    APP_V2_CSS_DIR,
    APP_V2_CSS_SOURCE,
    APP_V2_JS_SOURCES,
    getAppCss,
    getAppJs,
    getAppV2Css,
    getAppV2Js,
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

test("/app.css inlines the widgets' token sheet and its own partials, leaving no marker", async () => {
    const css = await getAppCss();
    expect(includes(css)).toEqual([]);
    expect(css).toContain(await read(WIDGET_TOKENS));
    const own = includes(await read(APP_CSS_SOURCE)).filter((rel) =>
        rel.startsWith("../../app/"),
    );
    expect(own.length).toBeGreaterThan(0);
    for (const rel of own) {
        const partial = await read(
            `./public/app/${rel.slice("../../app/".length)}`,
        );
        if (includes(partial).length === 0) expect(css, rel).toContain(partial);
    }
});

test("/app-v2.css inlines every partial its include list names, leaving no marker", async () => {
    const css = await getAppV2Css();
    expect(includes(css)).toEqual([]);
    const listed = includes(await read(APP_V2_CSS_SOURCE));
    expect(listed).toContain("tokens.css");
    for (const rel of listed) {
        const partial = await read(`${APP_V2_CSS_DIR}/${rel}`);
        if (includes(partial).length === 0) expect(css, rel).toContain(partial);
    }
});

test.each([
    ["/app.js", getAppJs, APP_JS_SOURCES],
    ["/app-v2.js", getAppV2Js, APP_V2_JS_SOURCES],
] as const)(
    "%s wraps every client source in its own function",
    async (_, get, sources) => {
        const js = await get();
        for (const path of sources) {
            expect(js, path).toContain(lastLine(await read(path)));
        }
        expect(js.split("(function () {\n").length - 1).toBeGreaterThanOrEqual(
            sources.length,
        );
    },
);
