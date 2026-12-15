# Household app styling

Read this before touching `apps/web/public/app/`, `packages/tokens/src/tokens.ts`, `packages/tokens/src/brand.ts`, `apps/web/src/web/components/`, `apps/web/src/web/shell*.ts`, or before writing page markup. Routes and Turbo are in `docs/agents/web-app.md`; chat widget styling is in `docs/agents/widgets.md`.

## One stylesheet

`/app.css` is the one stylesheet, assembled in cascade order from `apps/web/public/app/v2/app.css`: first the base, the generated shared `tokens.css`, `apps/web/public/app/{base,form,table,seg}.css` (the app's own, first copied from the retired v1 widget partials), then the app-only brand layer, `apps/web/public/app/brand.css` (APP palette, self-hosted Geist / Bricolage Grotesque) and `apps/web/public/app/motion.css` (keyframes, reduced-motion guard), then `apps/web/public/app/v2/legacy.css` (the base rules of the household app: page, native controls, form rhythm, disclosure); after them the shell.

The shell part of it follows the base: `apps/web/public/app/v2/app.css` is the one include list (the base files above, then the shell's `tokens.css`, then one partial per area), partials resolve against `apps/web/public/app/v2/` (`shared/…` is the widgets' generated tokens, `../…` is `apps/web/public/app/`), and every class in a shell partial starts with `fd-`. Every page, the login page, the gate pages, the share page and the share probe load this one sheet, so the base rules and the shell rules reach all of them. `components-css.test.ts` fails on a colour literal or a non-`fd-` class in `components.css`.

## Tokens

Colours, type sizes (`--fs-*`) and radii (`--r-*`) live in `packages/tokens/src/tokens.ts`. `bun run gen:tokens` writes:

- `packages/widgets/src/shared/tokens.css` (the NEUTRAL base);
- `packages/widgets/src/shared/v2/tokens.css` (Theme palette for v2 widgets);
- `apps/web/public/app/brand.css`;
- `apps/web/public/app/v2/tokens.css` (the shell palette, mirroring `design/figcraft-variables.json`).

`packages/tokens/src/tokens.test.ts` and `packages/tokens/src/tokens-v2.test.ts` fail when a committed file drifts. A token change reaches the widgets and the app together; check both (`bun run harness`, `bun run preview:app --shots`).

## Assembly and client scripts

Entrance animations are gated on `html.fx`, set by an inline head script (`ENTRANCE_FX_SCRIPT` in `apps/web/src/web/shell.ts`) before the first paint and never under `prefers-reduced-motion`; the entrance fade of `.app-main` also needs `html.fx-enter`, which `apps/web/src/web/client/shell.js` ends after a second and before any Turbo visit renders, so only a full load fades. App pages emit data attributes, not `<script>` blocks; client behaviour ships as one `/app.js` (`getAppJs()`: the Turbo bundle, then one IIFE per file: the shared ones in `apps/web/src/web/client/`, then the shell's in `client/v2/`, in `APP_JS_SOURCES` order). `getAppCss()` and `getAppJs()` in `apps/web/src/widgets.ts` assemble with the widget resolver (`v2/app.css` reaches app-only partials as `../…`), cache, and warm at boot.

## Brand layer stays out of widgets

Chat widgets never include the brand layer or web fonts; they use the Theme palette and a system font. `apps/web/src/app-brand.test.ts` fails if Geist, Bricolage or `/fonts/` reach a widget partial, or if widget v2 tokens leak into `getAppCss()` / `brand.css`. Brand changes go in `brand.css`, `legacy.css` or the shell partials, never in a widget partial.

## Brand icons

`packages/tokens/src/brand.ts` holds the logo as hand-built SVG geometry: the bare mark, a light tile (green on `#f1f1f1`), a dark tile (white on `#383838`) and an adaptive favicon that switches on `prefers-color-scheme`. `packages/tokens/gen-icons.ts` (`bun run gen:icons`, needs `rsvg-convert` and ImageMagick) writes `apps/web/public/brand/*.svg`, `apps/web/public/favicon.ico` and `apps/web/public/apple-touch-icon.png` from it; `packages/tokens/src/brand.test.ts` fails when the committed SVGs drift from the module. `/brand/:file` serves the SVGs straight from the module. Do not hand-edit the generated files.

## Markup rules

- **Plain markup inside `.native`.** App pages render inside `<main class="app-main native">`. `form.css` styles native `input` / `select` / `textarea` / `button` there through `:where(.native …)`, which has zero specificity, so a component class on the same element always wins. Never add a bare `.native button` rule: it outranks `.btn-primary`. App-layer rules in `legacy.css` follow the same convention.
- **The vocabulary.** Every page is built from the `fd-` components in `apps/web/src/web/components/v2/`, which take typed `Html` and escape every string through `esc`; a page never hand-writes their markup, and nothing under `apps/web/src/web/pages/` imports the retired `ui.ts` (`apps/web/src/web/components/ui.test.ts` fails if one does). A page sits in a Page layout (`.fd-page-layout`) under a Page header (`.fd-page-header`, or the Detail bar `.fd-detail-bar` on a sub-page), with Section headers (`.fd-section-header`) over flat List groups (`.fd-list-group`) of Item rows (`.fd-item-row`; the food, fridge, grocery, usual and search rows of `rows.ts` are `.fd-row`). A row with a pull-down is `menuRow` (`.fd-menu` anchored to the row), so a single-value picker is never a sheet. Buttons are `button()` (`.fd-btn`; icon buttons are `.fd-btn--icon`), a label above its control is the Field component (`.fd-field`), search is `.fd-search-field`, and choices are `.fd-segmented`, `.fd-chip` and `.fd-tabs`. Secondary forms (add, edit) open in a sheet from parts (`.fd-sheet`, `apps/web/src/web/components/v2/sheet.ts`: `sheetHeader`, `sheetSection`, `sheetActions`; `openOnLoad` reopens it on a refused post), and a destructive action asks inside its ⋯ menu (`menu` with a `destructive` item), except a danger row at the bottom of a page (Log out, Remove a member), which confirms in a sheet; there is no `modal`, `confirmModal` or `kind: "edit"` sheet any more. An error that does not belong inside a sheet is a banner under the page header (`settingsErrorBanner` on Settings pages). A form that must not add a box to its row is `.fd-inline-form` (`display: contents`). `apps/web/src/web/components/field.test.ts` fails on a visible hand-written `<label for>` (visually hidden in-row labels are exempt) and on a negative label margin coming back. Settings pages render inside the shell with a back link (`pages/v2/settings-shared.ts`), and Settings › Help (`/settings/help`) is a short glossary in `pages/v2/settings-help.ts`; the gate pages (create household, no household, not allowed, not found) are the Brand hero (`.fd-brand-hero`) and a column from `pages/v2/gate.ts`, wrapped by `renderGatePage` with no bar. The one bare page left, the share probe, is hand-written markup in `apps/web/src/web/routes/share.ts` on the base stylesheet.
- **App-wide rules.** `apps/web/public/app/v2/app-rules.css` is the last partial of `/app.css`, so it wins ties with every earlier partial and with the base rules ahead of the shell. The app draws no scroll bar anywhere and no focus ring, border or tint on any control, after a tap, a click or the keyboard alike (the owner's call, keyboard included). Do not add `:focus-visible` rings or focus fills back; hover and pressed states stay. `apps/web/src/app-v2.test.ts` fails when a partial draws a focus style.
- **Chevrons.** A row shows a right chevron only when it opens a page or a new sheet. Drop-downs, the month picker, toggles and inline inputs show none; a Help accordion shows a small down marker.
- **One accent, three themes.** The accent is `--accent` from `tokens.css` and nothing overrides it: no swatch picker and no inline accent. `profiles.theme` is `light`, `dark` or null (System). Explicit themes stamp `data-theme` on `<html>` (`htmlOpen` in `apps/web/src/web/shell.ts`); System leaves it off so the media query decides. The brand layer changes surfaces and type only; it never redefines `--accent` or a nutrient colour.
- **`[hidden]` is `display: none !important`** in `legacy.css`. Component `display` rules used to override the attribute.
- **Test-pinned class names.** Some classes are asserted exactly by tests (see `apps/web/src/app-css.test.ts` and the tests beside the components and pages). Style those by name in `legacy.css` rather than appending classes in markup.

`apps/web/src/docs-drift.test.ts` reads "The vocabulary." bullet above and fails when it names a class the shipped CSS no longer styles. Keep it one line starting `- **The vocabulary.**`.
