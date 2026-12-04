// Assembles the self-contained chat widget HTML from the shared source partials,
// so the shared design tokens, components and MCP Apps host bridge live in exactly
// one place instead of being copy-pasted into every widget.
//
// Sources live under src/ (templates/ + shared/). The TS server assembles each
// widget on first use (and warms them at boot) through getWidgetHtml; the Python
// api serves the files `bun run widgets:build` writes:
//
//     dist/<template>.html   one per widget, the bytes the TS server serves
//     dist/manifest.json     widget key -> { file, sha256, bytes }
//
// The iframe CSP forbids external CSS/JS, so "reuse" means inlining the partials,
// which is exactly what the `@include` markers below do. A partial is pulled in
// with a marker that is a valid CSS *and* JS comment, so a template still parses
// on its own:
//
//     /*@include shared/tokens.css@*/
//     /*@include shared/bridge.js@*/
//
// Markers resolve relative to src/ and expand recursively.

import { createHash } from "node:crypto";
import { join } from "node:path";

/** This package's folder, and the repo root `@inlinets` paths resolve from. */
export const WIDGETS_DIR = import.meta.dir;
export const REPO_ROOT = join(import.meta.dir, "../..");
export const SRC_DIR = join(WIDGETS_DIR, "src");
export const DIST_DIR = join(WIDGETS_DIR, "dist");

export const INCLUDE_RE = /\/\*@include\s+([^\s@]+)\s*@\*\//g;

// Second marker: inline a TypeScript module as plain JS, by its repo-root path.
//
//     /*@inlinets apps/server/src/domain/csv.ts@*/
//
// Exists so a widget can use tested server-side code instead of a hand-copied
// twin. The CSV parser is the case in point: it faces arbitrary user files, so it
// belongs in the app with fixture tests, but the widget needs it inside the iframe
// where nothing can be imported. Transpiling the real module keeps the two from
// drifting. Only works for modules with NO runtime imports (csv.ts has none):
// there is no bundler here, just type-stripping.
export const INLINE_TS_RE = /\/\*@inlinets\s+([^\s@]+)\s*@\*\//g;

const WIDGET_JS_MINIFIER = new Bun.Transpiler({
    loader: "js",
    minifyWhitespace: true,
});

/** The JS an `@inlinets` marker naming `relPath` (repo-root relative) expands to. */
export async function inlineTs(relPath: string): Promise<string> {
    const file = Bun.file(join(REPO_ROOT, relPath));
    if (!(await file.exists())) {
        throw new Error(`@inlinets source not found: ${relPath}`);
    }
    const ts = await file.text();
    if (/^\s*import\s/m.test(ts)) {
        throw new Error(
            `@inlinets ${relPath} has runtime imports; only self-contained modules can be inlined`,
        );
    }
    const js = new Bun.Transpiler({ loader: "ts" }).transformSync(ts);
    // Strip module syntax: the result is spliced into a plain <script>, where a
    // bare `export` is a syntax error.
    return js
        .replace(/^export\s+default\s+/gm, "")
        .replace(/^export\s+/gm, "")
        .replace(/^\s*export\s*\{[^}]*\};?\s*$/gm, "");
}

// ui:// resource name -> template file under src/templates/v2/.
// The v1 widgets are retired; v2 is the only set, kept in its v2/ folder.
export const WIDGET_TEMPLATES: Record<string, string> = {
    "nutrition-summary": "nutrition-summary.html",
    "goal-progress": "goal-progress.html",
    "meal-logged": "meal-logged.html",
    trends: "trends.html",
    "weight-trends": "weight-trends.html",
    "import-meals": "import-meals.html",
    "grocery-list": "grocery-list.html",
    fridge: "fridge.html",
    attention: "attention.html",
    "use-soon": "use-soon.html",
    "recipe-card": "recipe-card.html",
    "product-score": "product-score.html",
    "restock-nudge": "restock-nudge.html",
    "week-plan": "week-plan.html",
    // Dev-only visual reference for the shared components. Listed here so it is
    // assembled and covered by widgets.test.ts, but NO ui:// resource and no
    // tool reference it, so no client can reach it. View via `bun run harness`.
    "component-gallery": "component-gallery.html",
};

/** Per-widget size caps for assembled MCP widget HTML (bytes = 1024). */
export const WIDGET_BUDGETS: Record<string, { raw: number; gzip: number }> =
    Object.fromEntries(
        Object.keys(WIDGET_TEMPLATES).map((key) => [
            key,
            key === "import-meals"
                ? { raw: 80 * 1024, gzip: 24 * 1024 }
                : { raw: 60 * 1024, gzip: 20 * 1024 },
        ]),
    );

// Per instance by design: assembled widget HTML keyed by widget key; identical bytes on every instance for the same build.
const cache = new Map<string, string>();

function resolveTemplateRelPath(key: string): string {
    const file = WIDGET_TEMPLATES[key];
    if (!file) throw new Error(`unknown widget: ${key}`);
    return `templates/v2/${file}`;
}

/** Template filename (no v2/ prefix) for a widget key — used for ui:// URIs. */
export function widgetTemplateName(key: string): string {
    return WIDGET_TEMPLATES[key] ?? "";
}

/** Where an `@include` marker's path is read from. */
export type IncludeResolver = (rel: string) => string;

/** The widgets' own resolver: a path under src/. */
export const fromWidgetSrc: IncludeResolver = (rel) => join(SRC_DIR, rel);

async function readPartial(
    rel: string,
    resolve: IncludeResolver,
): Promise<string> {
    const file = Bun.file(resolve(rel));
    if (!(await file.exists())) {
        throw new Error(`widget source partial not found: ${rel}`);
    }
    return file.text();
}

/**
 * Expand every @include marker in `text`, recursively, guarding against cycles.
 * Each marker's path is read from where `resolve` says (src/ unless a caller
 * names another root, as /app.css and /app-v2.css do).
 */
export async function resolveIncludes(
    text: string,
    fromPath: string,
    stack: string[],
    resolve: IncludeResolver = fromWidgetSrc,
): Promise<string> {
    const matches = [...text.matchAll(INCLUDE_RE)];
    if (matches.length === 0) return text;

    // Resolve each unique partial once, then substitute.
    const resolved = new Map<string, string>();
    for (const m of matches) {
        const rel = m[1];
        if (!rel || resolved.has(rel)) continue;
        if (stack.includes(rel)) {
            throw new Error(`@include cycle: ${[...stack, rel].join(" -> ")}`);
        }
        const raw = await readPartial(rel, resolve);
        resolved.set(
            rel,
            await resolveIncludes(raw, rel, [...stack, rel], resolve),
        );
    }
    return text.replace(INCLUDE_RE, (_full, rel) => resolved.get(rel) ?? "");
}

async function assembleTemplateRelPath(templateRel: string): Promise<string> {
    const template = await readPartial(templateRel, fromWidgetSrc);
    const withPartials = await resolveIncludes(template, templateRel, [
        templateRel,
    ]);

    // @inlinets runs after @include so a shared partial can pull it in too.
    const tsMatches = [...withPartials.matchAll(INLINE_TS_RE)];
    const compiled = new Map<string, string>();
    for (const m of tsMatches) {
        const rel = m[1];
        if (!rel || compiled.has(rel)) continue;
        compiled.set(rel, await inlineTs(rel));
    }
    const withTs =
        tsMatches.length === 0
            ? withPartials
            : withPartials.replace(
                  INLINE_TS_RE,
                  (_full, rel) => compiled.get(rel) ?? "",
              );

    return withTs;
}

/** Unminified widget document (partials expanded). */
export async function assembleSource(key: string): Promise<string> {
    return assembleTemplateRelPath(resolveTemplateRelPath(key));
}

function stripCssBlockComments(css: string): string {
    let out = "";
    let i = 0;
    while (i < css.length) {
        const ch = css[i]!;
        if (ch === '"' || ch === "'") {
            const quote = ch;
            out += ch;
            i++;
            while (i < css.length) {
                const c = css[i]!;
                out += c;
                if (c === "\\" && i + 1 < css.length) {
                    out += css[i + 1];
                    i += 2;
                    continue;
                }
                if (c === quote) {
                    i++;
                    break;
                }
                i++;
            }
            continue;
        }
        if (ch === "/" && css[i + 1] === "*") {
            i += 2;
            while (i < css.length && !(css[i] === "*" && css[i + 1] === "/")) {
                i++;
            }
            i += 2;
            continue;
        }
        out += ch;
        i++;
    }
    return out;
}

function minifyCssInStrings(css: string, fn: (s: string) => string): string {
    let out = "";
    let i = 0;
    while (i < css.length) {
        const ch = css[i]!;
        if (ch === '"' || ch === "'") {
            const quote = ch;
            let lit = ch;
            i++;
            while (i < css.length) {
                const c = css[i]!;
                lit += c;
                if (c === "\\" && i + 1 < css.length) {
                    lit += css[i + 1];
                    i += 2;
                    continue;
                }
                if (c === quote) {
                    i++;
                    break;
                }
                i++;
            }
            out += lit;
            continue;
        }
        const rest = css.slice(i);
        const m = rest.match(/^[^{}'"]+/);
        if (m) {
            out += fn(m[0]);
            i += m[0].length;
        } else {
            out += ch;
            i++;
        }
    }
    return out;
}

function collapseCssWhitespace(chunk: string): string {
    return chunk
        .replace(/\s*\{\s*/g, "{")
        .replace(/\s*\}\s*/g, "}")
        .replace(/\s*;\s*/g, ";")
        .replace(/,\s+/g, ",");
}

/** Conservative CSS minify for inline widget `<style>` bodies. */
export function minifyCss(css: string): string {
    const noComments = stripCssBlockComments(css);
    const lines = noComments
        .split("\n")
        .map((line) => line.trim())
        .filter((line) => line.length > 0);
    const joined = lines.join("\n");
    return minifyCssInStrings(joined, collapseCssWhitespace);
}

function trimHtmlLeadingIndent(html: string): string {
    const lines = html.split("\n");
    let minIndent = Infinity;
    for (const line of lines) {
        if (line.trim().length === 0) continue;
        const m = line.match(/^(\s+)/);
        if (m) minIndent = Math.min(minIndent, m[1]!.length);
        else {
            minIndent = 0;
            break;
        }
    }
    if (!Number.isFinite(minIndent) || minIndent === 0) {
        return lines.map((l) => l.trimEnd()).join("\n");
    }
    return lines
        .map((line) =>
            line.trim().length === 0 ? "" : line.slice(minIndent).trimEnd(),
        )
        .join("\n");
}

// Bun's whitespace minifier also drops directive prologues, which would
// silently turn a strict widget script into a sloppy one. Put it back.
const USE_STRICT_RE = /^\s*(["'])use strict\1\s*;?/;

function minifyScript(js: string): string {
    const min = WIDGET_JS_MINIFIER.transformSync(js);
    return USE_STRICT_RE.test(js) && !USE_STRICT_RE.test(min)
        ? `"use strict";${min}`
        : min;
}

const BLOCK_RE =
    /(<script\b[^>]*>)([\s\S]*?)(<\/script[^>]*>)|(<style\b[^>]*>)([\s\S]*?)(<\/style[^>]*>)/gi;

/** Minify assembled MCP widget HTML (scripts, styles, trim HTML indent). */
export function minifyWidgetHtml(html: string): string {
    const parts: string[] = [];
    let lastIndex = 0;
    for (const m of html.matchAll(BLOCK_RE)) {
        const index = m.index ?? 0;
        if (index > lastIndex) {
            parts.push(trimHtmlLeadingIndent(html.slice(lastIndex, index)));
        }
        if (m[1] !== undefined) {
            const open = m[1];
            const body = m[2] ?? "";
            const close = m[3] ?? "";
            parts.push(`${open}${minifyScript(body)}${close}`);
        } else if (m[4] !== undefined) {
            const open = m[4];
            const body = m[5] ?? "";
            const close = m[6] ?? "";
            parts.push(`${open}${minifyCss(body)}${close}`);
        }
        lastIndex = index + m[0].length;
    }
    if (lastIndex < html.length) {
        parts.push(trimHtmlLeadingIndent(html.slice(lastIndex)));
    }
    return parts.join("");
}

/** The fully inlined HTML for a widget, assembled and cached on first use. */
export async function getWidgetHtml(key: string): Promise<string> {
    const cached = cache.get(key);
    if (cached !== undefined) return cached;
    const raw = await assembleSource(key);
    const html = minifyWidgetHtml(raw);
    cache.set(key, html);
    return html;
}

/** One built widget, as dist/manifest.json lists it. */
export type ManifestEntry = { file: string; sha256: string; bytes: number };

/**
 * Write every widget to `outDir` (dist/ by default) as `<template>.html`, and
 * `manifest.json` listing each by key. Returns the manifest.
 */
export async function buildWidgets(
    outDir: string = DIST_DIR,
): Promise<Record<string, ManifestEntry>> {
    const manifest: Record<string, ManifestEntry> = {};
    for (const key of Object.keys(WIDGET_TEMPLATES)) {
        const html = await getWidgetHtml(key);
        const file = widgetTemplateName(key);
        const bytes = new TextEncoder().encode(html);
        await Bun.write(join(outDir, file), bytes);
        manifest[key] = {
            file,
            sha256: createHash("sha256").update(bytes).digest("hex"),
            bytes: bytes.length,
        };
    }
    await Bun.write(
        join(outDir, "manifest.json"),
        `${JSON.stringify(manifest, null, 4)}\n`,
    );
    return manifest;
}

if (import.meta.main) {
    const outDir = process.argv[2] ?? DIST_DIR;
    const manifest = await buildWidgets(outDir);
    console.log(
        `wrote ${Object.keys(manifest).length} widgets and manifest.json to ${outDir}`,
    );
}
