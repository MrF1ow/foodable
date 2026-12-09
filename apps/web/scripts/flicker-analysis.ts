/**
 * The flicker check's analysis (moved out of flicker-check.ts unchanged): what a
 * run's frames show, and when a missing navigation is skipped. Pure, so the
 * app's tests can import it without the script's browser and database code.
 */
export type Scheme = "light" | "dark";
export type VariantId = "motion" | "no-fade" | "reduced";

// ------------------------------------------------------------------ analysis

export type Frame = {
    t: number;
    doc: string;
    gen: number;
    ready: string;
    main: boolean;
    kids: number;
    opMax: number;
    opMin: number;
    fx: boolean;
    theme: string;
    bg: string;
    path: string;
};

export type Trace = {
    frames: Frame[];
    marks: { label: string; t: number }[];
    paints: { name: string; t: number }[];
};

export type Finding = { kind: string; detail: string };

export type RunResult = {
    nav: string;
    variant: VariantId;
    scheme: Scheme;
    rep: number;
    docs: number;
    bodies: number;
    frames: number;
    /** A frame whose main content was absent, invisible (opacity < 0.05) or,
     *  on a Turbo visit, not yet at full strength, after the new body had
     *  rendered; the first full load may fade in from blank once. */
    blank: Finding[];
    /** Content shown (opacity >= 0.95) and then dimmed again in the same body. */
    doublePaint: Finding[];
    /** The page background or theme attribute changed more than once, or back. */
    flips: Finding[];
    reload: boolean;
    fadeFrames: number;
    minOp: number;
    error?: string;
    checks: string[];
    checkFailures: string[];
};

const VISIBLE = 0.95;
const BLANK = 0.05;

/** Compress consecutive duplicates. */
function runs<T>(xs: T[]): T[] {
    const out: T[] = [];
    for (const x of xs)
        if (out.length === 0 || out[out.length - 1] !== x) out.push(x);
    return out;
}

/** `firstLoad`: the first full load of a window (it may fade in from blank
 *  once). A window that never leaves the start body is a morph refresh (the
 *  theme change, a form post back to its own page): the start body's frames
 *  after the mark are analysed, and one background and theme change is allowed. */
export function analyse(
    trace: Trace,
    startLabel: string,
    opts: { firstLoad: boolean },
): Omit<
    RunResult,
    "nav" | "variant" | "scheme" | "rep" | "error" | "checks" | "checkFailures"
> {
    const start = trace.marks.filter((m) => m.label === startLabel).pop();
    const t0 = start?.t ?? 0;
    // /health is the blank page a first-load window starts from.
    const all = trace.frames.filter((f) => f.path !== "/health");
    const before = all.filter((f) => f.t < t0).pop();
    const startKey = before ? `${before.doc}:${before.gen}` : null;
    const frames = all.filter((f) => f.t >= t0);
    const docs = [...new Set(frames.map((f) => f.doc))];
    const reload =
        !opts.firstLoad && before != null && docs.some((d) => d !== before.doc);
    const blank: Finding[] = [];
    const doublePaint: Finding[] = [];
    const flips: Finding[] = [];
    let fadeFrames = 0;
    let minOp = 1;
    const bodyKeys = [...new Set(frames.map((f) => `${f.doc}:${f.gen}`))];
    // The page the window started on is not part of it; every body after it is.
    const refresh =
        !opts.firstLoad && bodyKeys.length === 1 && bodyKeys[0] === startKey;
    const rendered = bodyKeys.filter(
        (k) =>
            !k.endsWith(":-1") && (opts.firstLoad || refresh || k !== startKey),
    );
    for (const key of rendered) {
        const fs = frames.filter((f) => `${f.doc}:${f.gen}` === key);
        // A first full load may fade in from blank once, with html.fx set
        // before first paint; a Turbo visit may not.
        const firstOfLoad = opts.firstLoad && key === rendered[0];
        let shown = false;
        for (const f of fs) {
            const invisible = !f.main || f.kids === 0 || f.opMax < BLANK;
            // Still parsing: not a rendered page yet.
            if (f.ready === "loading" && invisible) continue;
            // How strongly the page shows: its most visible child on a first
            // load (the fade may stagger), but its least visible one on a Turbo
            // visit or refresh, where every child must be at full strength.
            const level = opts.firstLoad ? f.opMax : Math.min(f.opMax, f.opMin);
            minOp = Math.min(minOp, level);
            if (f.opMin < VISIBLE) fadeFrames++;
            if (level >= VISIBLE) {
                shown = true;
                continue;
            }
            // A Turbo visit's new page must be there at full strength from its
            // first frame: a fade in (opacity under 0.95) is a flash, whether
            // it starts from nothing or from partway.
            if (!opts.firstLoad && f.main && f.kids > 0) {
                blank.push({
                    kind: "blank frame",
                    detail: `${f.path}: main content dimmed to opacity ${level} on a Turbo render (fx ${f.fx})`,
                });
                break;
            }
            if (shown) {
                doublePaint.push({
                    kind: "double paint",
                    detail: `${f.path}: content shown, then opacity ${f.opMax} (fx ${f.fx})`,
                });
                break;
            }
            if (invisible && !(firstOfLoad && f.main && f.fx)) {
                blank.push({
                    kind: "blank frame",
                    detail: `${f.path}: ${!f.main ? "no .app-main" : f.kids === 0 ? "empty .app-main" : `main opacity ${f.opMax}`} (fx ${f.fx})`,
                });
                break;
            }
        }
    }
    // The page background and the theme attribute must settle at once: a
    // first colour that is not the last is a flash of the wrong theme.
    const inBodies = frames.filter(
        (f) => rendered.includes(`${f.doc}:${f.gen}`) && f.ready !== "loading",
    );
    // A theme change on the same body is one change, so two values in a row.
    const allowed = refresh ? 2 : 1;
    const bgs = runs(inBodies.filter((f) => f.bg).map((f) => f.bg));
    const themes = runs(inBodies.map((f) => f.theme));
    if (bgs.length > allowed)
        flips.push({
            kind: "background flip",
            detail: `${bgs.length} colours in a row: ${bgs.join(" -> ")}`,
        });
    if (themes.length > allowed)
        flips.push({
            kind: "theme attribute flip",
            detail: `${themes.length} values in a row: ${themes.map((t) => t || "(none)").join(" -> ")}`,
        });
    return {
        docs: docs.length,
        bodies: rendered.length,
        frames: frames.length,
        blank,
        doublePaint,
        flips,
        reload,
        fadeFrames,
        minOp,
    };
}

// -------------------------------------------------------------- the browser

export type Nav = {
    name: string;
    /** The page the run starts on (a full load, outside the window). */
    start: string;
    /** What to click; an array is tried in order. */
    click: string[];
    /** The path the click lands on; the start path itself for a form post that
     *  comes back to its own page (a morph refresh of the same body). */
    lands?: string;
    themeChange?: boolean;
    /** Not present on a baseline commit (`--baseline`): n/a there, a failure
     *  on the head under test. */
    optional?: boolean;
    /** Steps on the start page before the window opens (open a sheet, type). */
    prepare?: (page: any) => Promise<void>;
};

/** A navigation whose control is missing is skipped (n/a) only on a baseline
 *  commit that predates its page; on the head under test it fails. */
export function skipsMissingNav(nav: Nav, baseline: boolean): boolean {
    return !!nav.optional && baseline;
}
