import { expect, test } from "bun:test";

// Drives the real sheet.js against a fake window / document / dialog. No DOM
// library: the fakes implement only
// what the module touches.

type Listener = (e: any) => void;

class FakeEl {
    listeners: Record<string, Listener[]> = {};
    style: Record<string, string> = {};
    attrs = new Set<string>();
    children: FakeEl[] = [];
    focused = false;
    isConnected = true;
    hidden = false;
    disabled = false;
    /** False for a control CSS removes from the layout (display: none). */
    rendered = true;
    getClientRects() {
        return this.rendered ? [{}] : [];
    }
    classList = { contains: (c: string) => this.classes.includes(c) };
    get tagName() {
        return this.tag.toUpperCase();
    }
    constructor(
        readonly tag: string,
        readonly classes: string[] = [],
        public parent: FakeEl | null = null,
    ) {
        parent?.children.push(this);
    }
    addEventListener(type: string, fn: Listener, opts?: { once?: boolean }) {
        const wrapped: Listener = opts?.once
            ? (e) => {
                  this.removeEventListener(type, wrapped);
                  fn(e);
              }
            : fn;
        (this.listeners[type] ??= []).push(wrapped);
    }
    removeEventListener(type: string, fn: Listener) {
        this.listeners[type] = (this.listeners[type] ?? []).filter(
            (l) => l !== fn,
        );
    }
    fire(type: string, e: Record<string, unknown> = {}) {
        const event = { type, target: this, ...e };
        for (const fn of [...(this.listeners[type] ?? [])]) fn(event);
    }
    count(type: string) {
        return (this.listeners[type] ?? []).length;
    }
    matches(sel: string) {
        return sel.split(",").some((part) => {
            const s = part.trim();
            if (s.startsWith("[")) return this.attrs.has(s.slice(1, -1));
            return s.startsWith(".")
                ? this.classes.includes(s.slice(1))
                : this.tag === s;
        });
    }
    closest(sel: string): FakeEl | null {
        for (let el: FakeEl | null = this; el; el = el.parent) {
            if (el.matches(sel)) return el;
        }
        return null;
    }
    contains(other: FakeEl) {
        for (let el: FakeEl | null = other; el; el = el.parent) {
            if (el === this) return true;
        }
        return false;
    }
    focus() {
        focusLog.push(this);
        this.focused = true;
    }
}

const focusLog: FakeEl[] = [];

class FakeDialog extends FakeEl {
    open = false;
    showCalls = 0;
    closeCalls = 0;
    /** Real browsers queue the close event; hold it until flush(). */
    deferClose = false;
    private pendingClose = false;
    field: FakeEl | null = null;
    panel: FakeEl;
    handle: FakeEl;
    head: FakeEl;
    headButton: FakeEl;
    body: FakeEl;
    constructor(
        readonly doc: FakeDoc,
        withField = false,
        reopen = false,
    ) {
        super("dialog", ["fd-sheet"]);
        if (reopen) this.attrs.add("data-sheet-open-on-load");
        this.panel = new FakeEl("div", ["fd-sheet-panel"], this);
        this.handle = new FakeEl("div", ["fd-sheet-handle"], this.panel);
        this.head = new FakeEl("header", ["fd-sheet__header"], this.panel);
        this.headButton = new FakeEl("button", [], this.head);
        this.body = new FakeEl("div", ["fd-sheet-body"], this.panel);
        if (withField) this.field = new FakeEl("input", [], this.body);
        doc.dialogs.push(this);
    }
    hasAttribute(name: string) {
        return this.attrs.has(name);
    }
    /** What the Tab trap collects; set by the trap tests. */
    tabbables: FakeEl[] = [];
    querySelectorAll() {
        return this.tabbables;
    }
    querySelector(sel: string) {
        if (sel.includes("input")) return this.field;
        if (sel === ".fd-sheet-panel") return this.panel;
        return null;
    }
    showModal() {
        this.showCalls += 1;
        this.fire("beforetoggle", {
            newState: "open",
            target: this,
        });
        // A dialog's events pass the document in the capture phase.
        this.doc.fire("beforetoggle", { newState: "open", target: this });
        this.open = true;
        // The real toggle event is queued; tests fire it on demand.
    }
    close() {
        this.closeCalls += 1;
        if (!this.open) return;
        this.open = false;
        if (this.deferClose) this.pendingClose = true;
        else {
            this.fire("close");
            this.doc.fire("close", { target: this });
        }
    }
    flush() {
        if (!this.pendingClose) return;
        this.pendingClose = false;
        this.fire("close");
        this.doc.fire("close", { target: this });
    }
    /** Set to give the sheet a box (a bottom sheet 300..844 on a 390 page). */
    rect: { left: number; right: number; top: number; bottom: number } | null =
        null;
    getBoundingClientRect() {
        return this.rect ?? { left: 0, right: 0, top: 0, bottom: 0 };
    }
    setPointerCapture() {}
    releasePointerCapture() {}
}

/**
 * A modal dialog that is not a sheet: the barcode scanner, full screen, opened
 * from inside the log sheet. It is in the top layer above every sheet.
 */
class FakeForeignDialog extends FakeEl {
    open = false;
    rect = { left: 0, right: 390, top: 0, bottom: 844 };
    closeButton = new FakeEl("button", ["fd-scanner-head-close"], this);
    constructor(readonly doc: FakeEl) {
        super("dialog", ["fd-scanner"]);
    }
    showModal() {
        this.fire("beforetoggle", { newState: "open", target: this });
        this.doc.fire("beforetoggle", { newState: "open", target: this });
        this.open = true;
    }
    close() {
        if (!this.open) return;
        this.open = false;
        this.fire("close");
        this.doc.fire("close", { target: this });
    }
    getBoundingClientRect() {
        return this.rect;
    }
}

class FakeDoc extends FakeEl {
    dialogs: FakeDialog[] = [];
    body = new FakeEl("body");
    activeElement: FakeEl | null = null;
    constructor() {
        super("document");
    }
    querySelectorAll(sel: string) {
        if (sel === "dialog.fd-sheet[open]") {
            return this.dialogs.filter((d) => d.open);
        }
        return sel === "dialog.fd-sheet" ? this.dialogs : [];
    }
}

function setup(
    media: {
        coarse?: boolean;
        wide?: boolean;
        reduced?: boolean;
        viewport?: boolean;
    } = {},
) {
    focusLog.length = 0;
    const state = { coarse: true, wide: false, reduced: false, ...media };
    const doc = new FakeDoc();
    const scrolls: Array<[number, number]> = [];
    const dispatched: Array<{ type: string; detail: unknown }> = [];
    const hooks: Array<(root: FakeDoc) => void> = [];
    // A fake visualViewport (844px tall page; the keyboard shrinks `height`).
    const viewport = media.viewport
        ? Object.assign(new FakeEl("visualviewport"), {
              height: 844,
              offsetTop: 0,
          })
        : undefined;
    // The layout viewport stays 844px; iOS shrinks innerHeight with the
    // keyboard, so the module must not read it (set lower here on purpose).
    if (viewport) {
        (doc as any).documentElement = { clientHeight: 844 };
    }
    const window = {
        innerHeight: 600,
        visualViewport: viewport,
        FoodableApp: {
            onLoad: (fn: (root: FakeDoc) => void) => {
                hooks.push(fn);
                fn(doc);
            },
        },
        matchMedia: (q: string) => ({
            matches:
                (q.includes("pointer: coarse") && state.coarse) ||
                (q.includes("min-width: 1024px") && state.wide) ||
                (q.includes("prefers-reduced-motion") && state.reduced),
        }),
        scrollY: 120,
        scrollTo: (x: number, y: number) => scrolls.push([x, y]),
        dispatchEvent: (e: { type: string; detail: unknown }) =>
            dispatched.push({ type: e.type, detail: e.detail }),
    };
    return { doc, window, state, scrolls, dispatched, hooks, viewport };
}

const source = await Bun.file("./src/web/client/v2/sheet.js").text();
const exported = new Function(`return (${JSON.stringify({})}, null)`);
void exported;

function load(ctx: ReturnType<typeof setup>) {
    new Function("window", "document", source)(ctx.window, ctx.doc);
}

test.each([
    [
        "Turbo fridge",
        true,
        "/kitchen/fridge?item=one",
        ["/kitchen/fridge?item=one"],
    ],
    [
        "native groceries",
        false,
        "/kitchen/groceries?store=a&store=b%26c&line=one%3Ftwo",
        ["/kitchen/groceries?store=a&store=b%26c&line=one%3Ftwo"],
    ],
    ["an external URL", false, "//example.test/kitchen/fridge?item=one", []],
    ["a non-HTTP URL", false, "javascript:0", []],
    ["a missing row", true, "/kitchen/groceries?store=a", []],
    ["a missing target", true, null, []],
] as const)(
    "a missing deferred fragment only navigates to a kitchen deep link (%s)",
    async (_label, turbo, fallback, expected) => {
        const ctx = setup();
        const visits: string[] = [];
        const visit = (url: string) => visits.push(url);
        const window = Object.assign(ctx.window, {
            Turbo: turbo ? { visit } : undefined,
            location: { assign: visit },
        });
        const loadDeferred = new Function(
            "window",
            "document",
            "fetch",
            `${source}\nreturn window.FoodableApp.openDeferredSheet;`,
        )(window, ctx.doc, async () => new Response(null, { status: 404 }));
        const slot = {
            isConnected: true,
            getAttribute(name: string) {
                return name === "data-fd-sheet-src"
                    ? "/items/one/sheet"
                    : fallback;
            },
        };
        const busy = new Set<string>();
        const invoker = {
            setAttribute: (name: string) => busy.add(name),
            removeAttribute: (name: string) => busy.delete(name),
        };
        expect(loadDeferred(null, invoker)).toBe(false);
        expect(loadDeferred(slot, invoker)).toBe(true);
        expect(busy.has("aria-busy")).toBe(true);
        await Promise.resolve();
        expect(visits).toEqual([...expected]);
        expect(busy.has("aria-busy")).toBe(false);
    },
);

function deferredSheetRig(
    fetchFragment: (
        url: string,
        options: { signal: AbortSignal },
    ) => Promise<Response>,
    abortSignal: Pick<typeof AbortSignal, "any" | "timeout"> = AbortSignal,
) {
    const ctx = setup();
    const id = "fd-fridge-item-one";
    const dialog = Object.assign(new FakeDialog(ctx.doc), {
        id,
        matches: (selector: string) => selector === "dialog.fd-sheet",
    });
    const doc = Object.assign(ctx.doc, {
        createElement: () => ({ content: { firstElementChild: dialog } }),
    });
    const visits: string[] = [];
    const window = Object.assign(ctx.window, {
        Turbo: { visit: (url: string) => visits.push(url) },
    });
    Object.assign(window.FoodableApp, { reinit() {} });
    const loadDeferred = new Function(
        "window",
        "document",
        "fetch",
        "AbortSignal",
        `${source}\nreturn window.FoodableApp.openDeferredSheet;`,
    )(window, doc, fetchFragment, abortSignal);
    const inserted: FakeDialog[] = [];
    const slot = {
        id,
        isConnected: true,
        getAttribute(name: string) {
            return name === "data-fd-sheet-src"
                ? "/kitchen/fridge/items/one/sheet"
                : "/kitchen/fridge?item=one";
        },
        replaceWith(replacement: FakeDialog) {
            inserted.push(replacement);
        },
    };
    const busy = new Set<string>();
    const invoker = {
        setAttribute: (name: string) => busy.add(name),
        removeAttribute: (name: string) => busy.delete(name),
        focus() {},
    };
    return {
        doc,
        dialog,
        visits,
        inserted,
        busy,
        open: () => loadDeferred(slot, invoker),
    };
}

test.each([200, 404])(
    "a deferred fetch (%i) leaves a dialog opened while waiting alone",
    async (status) => {
        let respond!: (response: Response) => void;
        const pending = new Promise<Response>((resolve) => {
            respond = resolve;
        });
        const { doc, dialog, visits, inserted, busy, open } = deferredSheetRig(
            () => pending,
        );
        expect(open()).toBe(true);
        expect(busy.has("aria-busy")).toBe(true);
        const other = new FakeForeignDialog(doc);
        other.showModal();
        respond(new Response(null, { status }));
        await new Promise<void>((resolve) => setImmediate(resolve));
        expect(other.open).toBe(true);
        expect(inserted).toEqual([]);
        expect(dialog.showCalls).toBe(0);
        expect(visits).toEqual([]);
        expect(busy.has("aria-busy")).toBe(false);
    },
);

test("a deferred fetch times out after eight seconds and uses the deep link", async () => {
    const deadline = new AbortController();
    const timeouts: number[] = [];
    const { visits, inserted, busy, open } = deferredSheetRig(
        (_url, { signal }) =>
            new Promise((_resolve, reject) => {
                signal.addEventListener("abort", () => reject(signal.reason), {
                    once: true,
                });
            }),
        {
            any: AbortSignal.any.bind(AbortSignal),
            timeout(ms) {
                timeouts.push(ms);
                return deadline.signal;
            },
        },
    );
    expect(open()).toBe(true);
    expect(timeouts).toEqual([8000]);
    expect(busy.has("aria-busy")).toBe(true);
    deadline.abort(new DOMException("Fetch timed out", "TimeoutError"));
    await new Promise<void>((resolve) => setImmediate(resolve));
    expect(visits).toEqual(["/kitchen/fridge?item=one"]);
    expect(inserted).toEqual([]);
    expect(busy.has("aria-busy")).toBe(false);
});

function rig(
    opts: Parameters<typeof setup>[0] = {},
    dialogOpts: { field?: boolean; reopen?: boolean } = {},
) {
    const ctx = setup(opts);
    const dialog = new FakeDialog(ctx.doc, dialogOpts.field, dialogOpts.reopen);
    load(ctx);
    return { ...ctx, dialog };
}

function openIt(dialog: FakeDialog) {
    dialog.showModal();
    dialog.fire("toggle");
}

type Step = { y: number; t: number };

// Pointer helpers: pointerdown on the handle, moves on the document.
function drag(
    r: ReturnType<typeof rig>,
    steps: [Step, ...Step[]],
    from: FakeEl = r.dialog.handle,
) {
    const [first, ...rest] = steps;
    r.dialog.fire("pointerdown", {
        target: from,
        pointerId: 1,
        button: 0,
        clientY: first.y,
        timeStamp: first.t,
    });
    for (const s of rest) {
        r.doc.fire("pointermove", {
            pointerId: 1,
            clientY: s.y,
            timeStamp: s.t,
        });
    }
    const last = steps[steps.length - 1] as Step;
    r.doc.fire("pointerup", {
        pointerId: 1,
        clientY: last.y,
        timeStamp: last.t,
    });
}

test("registers once with FoodableApp.onLoad", () => {
    const r = rig();
    expect(r.hooks.length).toBe(1);
});

test("data-sheet-open-on-load opens the sheet and locks page scroll", () => {
    const r = rig({}, { reopen: true });
    expect(r.dialog.showCalls).toBe(1);
    expect(r.dialog.open).toBe(true);
    expect(r.doc.body.style.position).toBe("fixed");
    expect(r.doc.body.style.top).toBe("-120px");
});

test("a sheet without the attribute stays closed", () => {
    const r = rig();
    expect(r.dialog.showCalls).toBe(0);
    expect(r.doc.body.style.position).toBeUndefined();
});

test("re-running onLoad is idempotent: no doubled listeners, no second open", () => {
    const r = rig({}, { reopen: true });
    const before = {
        click: r.dialog.count("click"),
        close: r.dialog.count("close"),
        pointerdown: r.dialog.count("pointerdown"),
        toggle: r.dialog.count("toggle"),
    };
    for (const hook of r.hooks) hook(r.doc);
    expect(r.dialog.count("click")).toBe(before.click);
    expect(r.dialog.count("close")).toBe(before.close);
    expect(r.dialog.count("pointerdown")).toBe(before.pointerdown);
    expect(r.dialog.count("toggle")).toBe(before.toggle);
    expect(r.dialog.showCalls).toBe(1);
    // The document-level Turbo hooks are registered once per module load.
    expect(r.doc.count("turbo:before-render")).toBe(1);
    // ...and so is the backdrop dismissal.
    expect(r.doc.count("click")).toBe(1);
    expect(r.doc.count("touchend")).toBe(1);
});

test("open-on-load focuses once: the toggle that follows does not focus again", () => {
    const r = rig({}, { reopen: true, field: true });
    expect(focusLog).toEqual([r.dialog.field!]);
    r.dialog.fire("toggle");
    expect(focusLog).toEqual([r.dialog.field!]);
});

test("a late toggle event does not count an open sheet twice", () => {
    const r = rig({}, { reopen: true });
    r.dialog.fire("toggle");
    r.dialog.close();
    expect(r.doc.body.style.position).toBe("");
    expect(r.scrolls).toEqual([[0, 120]]);
});

test("opening focuses the first field, or the panel when there is none", () => {
    const withField = rig({}, { field: true });
    openIt(withField.dialog);
    expect(focusLog).toEqual([withField.dialog.field!]);
    const bare = rig();
    openIt(bare.dialog);
    expect(focusLog).toEqual([bare.dialog.panel]);
});

// Backdrop dismissal rides on one capture-phase listener set on `document`: a
// bottom sheet 390 wide filling y 300..844; the dimmed page is y < 300. Events
// are delivered on the document (target = what the engine reports), because
// where iOS delivers a backdrop tap is exactly what is unknown.
function boxed() {
    const r = rig();
    r.dialog.rect = { left: 0, right: 390, top: 300, bottom: 844 };
    openIt(r.dialog);
    return r;
}

type Spy = {
    stopped: boolean;
    prevented: boolean;
    stopPropagation: () => void;
    preventDefault: () => void;
};
function spy(): Spy {
    const s: Spy = {
        stopped: false,
        prevented: false,
        stopPropagation: () => (s.stopped = true),
        preventDefault: () => (s.prevented = true),
    };
    return s;
}
function click(
    r: ReturnType<typeof boxed>,
    target: FakeEl,
    x: number,
    y: number,
    extra: Record<string, unknown> = {},
) {
    const s = spy();
    r.doc.fire("click", {
        target,
        clientX: x,
        clientY: y,
        detail: 1,
        ...s,
        ...extra,
    });
    return s;
}
function press(
    r: ReturnType<typeof boxed>,
    target: FakeEl,
    x: number,
    y: number,
) {
    r.doc.fire("pointerdown", { target, clientX: x, clientY: y });
}

test("the dismissal listeners live on the document, not the dialog", () => {
    const r = boxed();
    for (const type of ["click", "pointerdown", "touchstart", "touchend"]) {
        expect(r.doc.count(type)).toBe(1);
        if (type !== "pointerdown") expect(r.dialog.count(type)).toBe(0);
    }
});

test("a backdrop click closes even when no pointerdown reached the dialog (iOS)", () => {
    const r = boxed();
    const s = click(r, r.dialog, 200, 100);
    expect(r.dialog.open).toBe(false);
    expect(s.stopped && s.prevented).toBe(true);
});

test("a backdrop tap delivered to the page behind (target = body) closes it and the page gets no click", () => {
    const r = boxed();
    press(r, r.doc.body, 200, 100);
    const s = click(r, r.doc.body, 200, 100);
    expect(r.dialog.open).toBe(false);
    // Stopped at the document in the capture phase: it never reaches the page.
    expect(s.stopped).toBe(true);
    expect(s.prevented).toBe(true);
});

test("a click on the document itself behind the sheet closes it too", () => {
    const r = boxed();
    click(r, r.doc, 200, 100);
    expect(r.dialog.open).toBe(false);
});

test("a click inside the sheet never closes it and is left alone", () => {
    const r = boxed();
    press(r, r.dialog.body, 200, 500);
    const s = click(r, r.dialog.body, 200, 500);
    expect(r.dialog.open).toBe(true);
    expect(s.stopped || s.prevented).toBe(false);
});

test("a click on the dialog's own padding does not close", () => {
    const r = boxed();
    press(r, r.dialog, 3, 500);
    click(r, r.dialog, 3, 500);
    expect(r.dialog.open).toBe(true);
    click(r, r.dialog, 200, 800);
    expect(r.dialog.open).toBe(true);
});

test("a press that began inside and was released on the backdrop does not close", () => {
    const r = boxed();
    press(r, r.dialog.body, 200, 500);
    click(r, r.dialog, 200, 100);
    expect(r.dialog.open).toBe(true);
    // ...and the next, clean backdrop click closes (the flag was consumed).
    click(r, r.dialog, 200, 100);
    expect(r.dialog.open).toBe(false);
});

test("a click with no pointer position does not dismiss", () => {
    const r = boxed();
    click(r, r.dialog, 200, 100, { detail: 0 }); // dialog.click() / keyboard
    expect(r.dialog.open).toBe(true);
    click(r, r.dialog, 0, 0);
    expect(r.dialog.open).toBe(true);
    r.doc.fire("click", { target: r.dialog, ...spy() });
    expect(r.dialog.open).toBe(true);
    click(r, r.dialog, 200, 100);
    expect(r.dialog.open).toBe(false);
});

test("only the topmost open sheet is dismissed", () => {
    const ctx = setup();
    const lower = new FakeDialog(ctx.doc);
    const upper = new FakeDialog(ctx.doc);
    load(ctx);
    for (const d of [lower, upper]) {
        d.rect = { left: 0, right: 390, top: 300, bottom: 844 };
        openIt(d);
    }
    ctx.doc.fire("click", {
        target: ctx.doc.body,
        clientX: 200,
        clientY: 100,
        detail: 1,
        ...spy(),
    });
    expect(upper.open).toBe(false);
    expect(lower.open).toBe(true);
    ctx.doc.fire("click", {
        target: ctx.doc.body,
        clientX: 200,
        clientY: 100,
        detail: 1,
        ...spy(),
    });
    expect(lower.open).toBe(false);
});

test("with no sheet open the document click is ignored", () => {
    const r = boxed();
    r.dialog.close();
    const s = click(r, r.doc.body, 200, 100);
    expect(s.stopped || s.prevented).toBe(false);
});

// The barcode scanner is a full-screen modal dialog opened from the Scan tile
// inside the open log sheet; the sheet stays open beneath it. Every tap on the
// scanner lands outside the sheet's box, so the sheet must not read them as
// taps on its own backdrop.
function scannerOverSheet() {
    const r = boxed();
    const scanner = new FakeForeignDialog(r.doc);
    scanner.showModal();
    return { ...r, scanner };
}

test("a tap on a dialog opened over the sheet is not a tap on the sheet's backdrop", () => {
    const r = scannerOverSheet();
    press(r, r.scanner.closeButton, 40, 60);
    const s = click(r, r.scanner.closeButton, 40, 60);
    expect(r.dialog.open).toBe(true);
    // Left alone, so the scanner's own Close handler gets the click.
    expect(s.stopped || s.prevented).toBe(false);
    // The same for a tap on the scanner itself (its padding, its stage).
    const t = click(r, r.scanner, 200, 100);
    expect(r.dialog.open).toBe(true);
    expect(t.stopped || t.prevented).toBe(false);
});

test("a touch on a dialog opened over the sheet neither closes the sheet nor is cancelled", () => {
    const r = scannerOverSheet();
    touchStart(r, r.scanner.closeButton, 40, 60);
    const s = touchEnd(r, r.scanner.closeButton, 40, 60);
    expect(r.dialog.open).toBe(true);
    expect(s.prevented || s.stopped).toBe(false);
    // And no click is swallowed afterwards: the scanner's Close gets it.
    const c = click(r, r.scanner.closeButton, 40, 60);
    expect(c.stopped || c.prevented).toBe(false);
});

test("a backdrop tap delivered to the page behind does not reach a sheet under a dialog", () => {
    const r = scannerOverSheet();
    press(r, r.doc.body, 200, 100);
    const s = click(r, r.doc.body, 200, 100);
    expect(r.dialog.open).toBe(true);
    expect(s.stopped || s.prevented).toBe(false);
});

test("once the dialog over it closes, the sheet is dismissed by its backdrop again", () => {
    const r = scannerOverSheet();
    r.scanner.close();
    const s = click(r, r.dialog, 200, 100);
    expect(r.dialog.open).toBe(false);
    expect(s.stopped && s.prevented).toBe(true);
});

test("a sheet opened over another dialog is still the one a backdrop tap dismisses", () => {
    const ctx = setup();
    const lower = new FakeDialog(ctx.doc);
    const upper = new FakeDialog(ctx.doc);
    load(ctx);
    lower.rect = { left: 0, right: 390, top: 300, bottom: 844 };
    openIt(lower);
    const scanner = new FakeForeignDialog(ctx.doc);
    scanner.showModal();
    upper.rect = { left: 0, right: 390, top: 300, bottom: 844 };
    openIt(upper);
    ctx.doc.fire("click", {
        target: ctx.doc.body,
        clientX: 200,
        clientY: 100,
        detail: 1,
        ...spy(),
    });
    expect(upper.open).toBe(false);
    // The older sheet is under the dialog still open above it.
    ctx.doc.fire("click", {
        target: ctx.doc.body,
        clientX: 200,
        clientY: 100,
        detail: 1,
        ...spy(),
    });
    expect(lower.open).toBe(true);
});

function touch(x: number, y: number) {
    return { clientX: x, clientY: y };
}
function touchStart(
    r: ReturnType<typeof boxed>,
    target: FakeEl,
    x: number,
    y: number,
) {
    r.doc.fire("touchstart", { target, touches: [touch(x, y)] });
}
function touchEnd(
    r: ReturnType<typeof boxed>,
    target: FakeEl,
    x: number,
    y: number,
) {
    const s = spy();
    r.doc.fire("touchend", {
        target,
        touches: [],
        changedTouches: [touch(x, y)],
        cancelable: true,
        ...s,
    });
    return s;
}

test("a still tap on the backdrop closes on touchend and cancels the click", () => {
    const r = boxed();
    touchStart(r, r.dialog, 200, 100);
    const s = touchEnd(r, r.dialog, 203, 101);
    expect(r.dialog.open).toBe(false);
    expect(s.prevented && s.stopped).toBe(true);
});

test("a still tap delivered to the page behind (target = body) closes it", () => {
    const r = boxed();
    touchStart(r, r.doc.body, 200, 100);
    const s = touchEnd(r, r.doc.body, 200, 100);
    expect(r.dialog.open).toBe(false);
    expect(s.prevented && s.stopped).toBe(true);
});

test("the click that follows a dismissing touch is swallowed, not delivered to the page", () => {
    const r = boxed();
    touchStart(r, r.doc.body, 200, 100);
    touchEnd(r, r.doc.body, 200, 100);
    const s = click(r, r.doc.body, 201, 100);
    expect(s.stopped && s.prevented).toBe(true);
    // Only that one: a later click on the page is the page's.
    const later = click(r, r.doc.body, 201, 100);
    expect(later.stopped || later.prevented).toBe(false);
});

test("a touch that starts inside, or drags, or starts on the backdrop and moves, does not close", () => {
    const r = boxed();
    touchStart(r, r.dialog.body, 200, 500);
    touchEnd(r, r.dialog, 200, 100); // began inside, ended on the backdrop
    expect(r.dialog.open).toBe(true);
    touchStart(r, r.dialog, 200, 100);
    touchEnd(r, r.dialog, 200, 160); // moved 60px: a swipe, not a tap
    expect(r.dialog.open).toBe(true);
    touchStart(r, r.dialog, 200, 100);
    r.doc.fire("touchcancel");
    touchEnd(r, r.dialog, 200, 100);
    expect(r.dialog.open).toBe(true);
});

test("a tap inside the sheet does not close it", () => {
    const r = boxed();
    touchStart(r, r.dialog.body, 200, 500);
    const s = touchEnd(r, r.dialog.body, 200, 500);
    expect(r.dialog.open).toBe(true);
    expect(s.prevented || s.stopped).toBe(false);
});

test("closing releases the scroll lock and restores the scroll position", () => {
    const r = rig();
    openIt(r.dialog);
    expect(r.doc.body.style.position).toBe("fixed");
    r.dialog.close();
    expect(r.doc.body.style.position).toBe("");
    expect(r.doc.body.style.top).toBe("");
    expect(r.scrolls).toEqual([[0, 120]]);
});

test("the lock is counted per sheet: it holds until the last one closes", () => {
    const ctx = setup();
    const a = new FakeDialog(ctx.doc);
    const b = new FakeDialog(ctx.doc);
    load(ctx);
    openIt(a);
    openIt(b);
    a.close();
    expect(ctx.doc.body.style.position).toBe("fixed");
    b.close();
    expect(ctx.doc.body.style.position).toBe("");
});

test("Esc (cancel) resets an in-flight drag and the sheet closes", () => {
    const r = rig();
    openIt(r.dialog);
    r.dialog.fire("pointerdown", {
        target: r.dialog.handle,
        pointerId: 1,
        button: 0,
        clientY: 100,
        timeStamp: 0,
    });
    r.doc.fire("pointermove", { pointerId: 1, clientY: 150, timeStamp: 50 });
    expect(r.dialog.style.transform).toBe("translateY(50px)");
    r.dialog.fire("cancel");
    expect(r.dialog.style.transform).toBe("");
    expect(r.dialog.style.transition).toBe("");
    expect(r.doc.count("pointermove")).toBe(0);
    r.dialog.close(); // the browser's own close after cancel
    expect(r.dialog.open).toBe(false);
    // The next gesture starts clean.
    drag(r, [
        { y: 100, t: 0 },
        { y: 110, t: 400 },
    ]);
    expect(r.dialog.style.transform).toBe("");
});

test("focus returns to the invoker after close", () => {
    const r = rig({}, { field: true });
    const trigger = new FakeEl("button");
    r.doc.activeElement = trigger;
    openIt(r.dialog);
    expect(r.dialog.field!.focused).toBe(true);
    r.dialog.close();
    expect(focusLog[focusLog.length - 1]).toBe(trigger);
});

test("the native command event names the invoker, even if focus never landed on it", () => {
    const r = rig({}, { field: true });
    const trigger = new FakeEl("button");
    r.doc.activeElement = r.doc.body; // Safari does not focus buttons on click
    r.dialog.fire("command", { source: trigger });
    openIt(r.dialog);
    r.dialog.close();
    expect(focusLog[focusLog.length - 1]).toBe(trigger);
});

test("focus is not restored to an invoker that left the page", () => {
    const r = rig({}, { field: true });
    const trigger = new FakeEl("button");
    r.doc.activeElement = trigger;
    openIt(r.dialog);
    trigger.isConnected = false;
    focusLog.length = 0;
    r.dialog.close();
    expect(focusLog).toEqual([]);
});

test("drag below the threshold snaps back and leaves the sheet open", () => {
    const r = rig();
    openIt(r.dialog);
    drag(r, [
        { y: 100, t: 0 },
        { y: 140, t: 300 },
        { y: 170, t: 600 }, // 70px, slow
    ]);
    expect(r.dialog.open).toBe(true);
    expect(r.dialog.style.transform).toBe("");
    // Animated snap-back, cleared by transitionend.
    expect(r.dialog.style.transition).toBe("transform 180ms ease-out");
    r.dialog.fire("transitionend");
    expect(r.dialog.style.transition).toBe("");
    expect(r.doc.count("pointermove")).toBe(0);
});

test("a flick whose finger rested before release is stale and snaps back", () => {
    const r = rig();
    openIt(r.dialog);
    r.dialog.fire("pointerdown", {
        target: r.dialog.handle,
        pointerId: 1,
        button: 0,
        clientY: 100,
        timeStamp: 0,
    });
    r.doc.fire("pointermove", { pointerId: 1, clientY: 120, timeStamp: 10 }); // 2px/ms
    r.doc.fire("pointerup", { pointerId: 1, clientY: 120, timeStamp: 1010 });
    expect(r.dialog.open).toBe(true);
    expect(r.dialog.style.transform).toBe("");
});

test("the sheet follows the finger while dragging, never above its resting place", () => {
    const r = rig();
    openIt(r.dialog);
    r.dialog.fire("pointerdown", {
        target: r.dialog.head,
        pointerId: 1,
        button: 0,
        clientY: 100,
        timeStamp: 0,
    });
    expect(r.dialog.style.transition).toBe("none");
    r.doc.fire("pointermove", { pointerId: 1, clientY: 60, timeStamp: 100 });
    expect(r.dialog.style.transform).toBe("translateY(0px)");
    r.doc.fire("pointermove", { pointerId: 1, clientY: 130, timeStamp: 200 });
    expect(r.dialog.style.transform).toBe("translateY(30px)");
});

test("drag past the distance threshold closes", () => {
    const r = rig();
    openIt(r.dialog);
    drag(r, [
        { y: 100, t: 0 },
        { y: 150, t: 400 },
        { y: 200, t: 800 }, // 100px > 80px, slow
    ]);
    expect(r.dialog.open).toBe(false);
    expect(r.dialog.style.transform).toBe("");
});

test("a fast flick closes even below the distance threshold", () => {
    const r = rig();
    openIt(r.dialog);
    drag(r, [
        { y: 100, t: 0 },
        { y: 120, t: 10 },
        { y: 150, t: 30 }, // 50px, 1.5px/ms
    ]);
    expect(r.dialog.open).toBe(false);
});

test("a twitch faster than the flick velocity but shorter than the minimum does not close", () => {
    const r = rig();
    openIt(r.dialog);
    drag(r, [
        { y: 100, t: 0 },
        { y: 105, t: 2 }, // 5px at 2.5px/ms
    ]);
    expect(r.dialog.open).toBe(true);
});

test("drag starting on a button, input or the body is ignored", () => {
    const r = rig({}, { field: true });
    openIt(r.dialog);
    drag(
        r,
        [
            { y: 100, t: 0 },
            { y: 300, t: 100 },
        ],
        r.dialog.headButton,
    );
    expect(r.dialog.open).toBe(true);
    drag(
        r,
        [
            { y: 100, t: 0 },
            { y: 300, t: 100 },
        ],
        r.dialog.field!,
    );
    expect(r.dialog.open).toBe(true);
    drag(
        r,
        [
            { y: 100, t: 0 },
            { y: 300, t: 100 },
        ],
        r.dialog.body,
    );
    expect(r.dialog.open).toBe(true);
    expect(r.dialog.style.transform).toBeUndefined();
});

test("drag is ignored with a fine pointer", () => {
    const r = rig({ coarse: false });
    openIt(r.dialog);
    drag(r, [
        { y: 100, t: 0 },
        { y: 300, t: 100 },
    ]);
    expect(r.dialog.open).toBe(true);
    expect(r.dialog.style.transform).toBeUndefined();
});

test("drag is ignored at the panel breakpoint (>= 1024px)", () => {
    const r = rig({ wide: true });
    openIt(r.dialog);
    drag(r, [
        { y: 100, t: 0 },
        { y: 300, t: 100 },
    ]);
    expect(r.dialog.open).toBe(true);
    expect(r.dialog.style.transform).toBeUndefined();
});

test("reduced motion: the snap back sets no transition", () => {
    const r = rig({ reduced: true });
    openIt(r.dialog);
    const seen: string[] = [];
    let current = "";
    Object.defineProperty(r.dialog.style, "transition", {
        get: () => current,
        set: (v: string) => {
            current = v;
            seen.push(v);
        },
    });
    drag(r, [
        { y: 100, t: 0 },
        { y: 140, t: 300 },
        { y: 160, t: 600 },
    ]);
    expect(r.dialog.open).toBe(true);
    expect(r.dialog.style.transform).toBe("");
    // "none" while the finger is down, then cleared: never an animated one.
    expect(seen.some((v) => v.includes("transform"))).toBe(false);
    expect(current).toBe("");
});

test("turbo:before-render closes open sheets, releases the lock and tells the shell", () => {
    const r = rig();
    r.dialog.deferClose = true;
    openIt(r.dialog);
    r.doc.fire("turbo:before-render");
    expect(r.dialog.open).toBe(false);
    expect(r.doc.body.style.position).toBe("");
    expect(r.scrolls).toEqual([[0, 120]]);
    expect(r.dispatched).toEqual([
        { type: "foodable:scroll-lock-release", detail: { y: 120 } },
    ]);
    // The queued close event then finds nothing left to release.
    r.dialog.flush();
    expect(r.scrolls.length).toBe(1);
    // A second swap with nothing open is a no-op.
    r.doc.fire("turbo:before-render");
    expect(r.scrolls.length).toBe(1);
});

test("turbo:before-morph-element releases the lock only for an fd-sheet", () => {
    const r = rig();
    r.dialog.deferClose = true;
    openIt(r.dialog);
    r.doc.fire("turbo:before-morph-element", {
        detail: { currentElement: new FakeEl("dialog", ["modal"]) },
    });
    expect(r.dialog.open).toBe(true);
    r.doc.fire("turbo:before-morph-element", {
        detail: { currentElement: r.dialog },
    });
    expect(r.dialog.open).toBe(false);
    expect(r.doc.body.style.position).toBe("");
});

test("a sheet closed before the swap: ours still releases the lock, once", () => {
    const r = rig();
    openIt(r.dialog);
    r.dialog.deferClose = true;
    // Something else closes the sheet first ...
    r.dialog.close();
    // ... ours then still releases the lock, and the queued close adds nothing.
    r.doc.fire("turbo:before-render");
    r.dialog.flush();
    expect(r.doc.body.style.position).toBe("");
    expect(r.scrolls.length).toBe(1);
});

test("a lock held by another module is left alone: the sheet neither takes nor clears it", () => {
    const ctx = setup();
    ctx.doc.body.style.position = "fixed";
    ctx.doc.body.style.top = "-40px";
    ctx.doc.body.style.width = "100%";
    const dialog = new FakeDialog(ctx.doc);
    load(ctx);
    openIt(dialog);
    expect(ctx.doc.body.style).toEqual({
        position: "fixed",
        top: "-40px",
        width: "100%",
    });
    dialog.close();
    expect(ctx.doc.body.style).toEqual({
        position: "fixed",
        top: "-40px",
        width: "100%",
    });
    expect(ctx.scrolls).toEqual([]);
});

test("a swap while another module owns the lock does not scroll or announce a release", () => {
    const ctx = setup();
    ctx.doc.body.style.position = "fixed";
    const dialog = new FakeDialog(ctx.doc);
    load(ctx);
    openIt(dialog);
    ctx.doc.fire("turbo:before-render");
    expect(ctx.scrolls).toEqual([]);
    expect(ctx.dispatched).toEqual([]);
    expect(ctx.doc.body.style.position).toBe("fixed");
});

test("a second sheet takes the lock once its other owner has let it go", () => {
    const ctx = setup();
    ctx.doc.body.style.position = "fixed";
    const first = new FakeDialog(ctx.doc);
    const second = new FakeDialog(ctx.doc);
    load(ctx);
    openIt(first);
    // The other owner lets go and clears the body styles.
    ctx.doc.body.style.position = "";
    openIt(second);
    expect(ctx.doc.body.style.position).toBe("fixed");
    second.close();
    expect(ctx.doc.body.style.position).toBe("fixed");
    first.close();
    expect(ctx.doc.body.style.position).toBe("");
});

// The on-screen keyboard (iOS covers the page instead of shrinking it).
function keyboard(
    r: ReturnType<typeof rig>,
    height: number,
    offsetTop = 0,
    event: "resize" | "scroll" = "resize",
) {
    const vv = r.viewport!;
    Object.assign(vv, { height: 844 - height - offsetTop, offsetTop });
    vv.fire(event);
}

test("an open bottom sheet is lifted above the keyboard and fits what is left", () => {
    const r = rig({ viewport: true }, { field: true });
    openIt(r.dialog);
    expect(r.dialog.style.bottom ?? "").toBe("");
    keyboard(r, 300);
    expect(r.dialog.style.bottom).toBe("300px");
    expect(r.dialog.style.maxHeight).toBe(`${Math.floor(544 * 0.9)}px`);
});

test("a Safari pan of the visual viewport is accounted for", () => {
    const r = rig({ viewport: true }, { field: true });
    openIt(r.dialog);
    // 300px keyboard, view panned 120px down: 424px visible, from y=120.
    keyboard(r, 300, 120, "scroll");
    expect(r.dialog.style.bottom).toBe("300px");
    expect(r.dialog.style.maxHeight).toBe(`${Math.floor(424 * 0.9)}px`);
});

test("the fit is cleared when the keyboard goes away and when the sheet closes", () => {
    const r = rig({ viewport: true }, { field: true });
    openIt(r.dialog);
    keyboard(r, 300);
    keyboard(r, 0);
    expect(r.dialog.style.bottom).toBe("");
    expect(r.dialog.style.maxHeight).toBe("");
    keyboard(r, 300);
    r.dialog.close();
    expect(r.dialog.style.bottom).toBe("");
    expect(r.dialog.style.maxHeight).toBe("");
});

test("a sheet opened while the keyboard is already up is fitted on open", () => {
    const r = rig({ viewport: true }, { field: true });
    keyboard(r, 250);
    openIt(r.dialog);
    expect(r.dialog.style.bottom).toBe("250px");
});

test("no keyboard fit at the panel breakpoint", () => {
    const r = rig({ viewport: true, wide: true }, { field: true });
    openIt(r.dialog);
    keyboard(r, 300);
    expect(r.dialog.style.bottom).toBe("");
});

test("closed sheets and browsers without visualViewport are left alone", () => {
    const r = rig({ viewport: true }, { field: true });
    keyboard(r, 300);
    expect(r.dialog.style.bottom).toBeUndefined();
    const bare = rig({}, { field: true });
    openIt(bare.dialog);
    expect(bare.dialog.style.bottom).toBeUndefined();
});

// ---- Tab trap in dialog and side sheets ----

function trapRig(placement: "fd-sheet--dialog" | "fd-sheet--side" | string) {
    const r = rig();
    r.dialog.classes.push(placement);
    const a = new FakeEl("button", [], r.dialog.body);
    const b = new FakeEl("input", [], r.dialog.body);
    const c = new FakeEl("button", [], r.dialog.body);
    r.dialog.tabbables = [a, b, c];
    return { ...r, a, b, c };
}

function tab(r: ReturnType<typeof trapRig>, active: FakeEl, shiftKey = false) {
    r.doc.activeElement = active;
    focusLog.length = 0;
    let prevented = false;
    r.dialog.fire("keydown", {
        key: "Tab",
        shiftKey,
        defaultPrevented: false,
        preventDefault: () => {
            prevented = true;
        },
    });
    return { prevented, focused: focusLog[focusLog.length - 1] ?? null };
}

for (const placement of ["fd-sheet--dialog", "fd-sheet--side"]) {
    test(`${placement}: Tab from the last control wraps to the first`, () => {
        const r = trapRig(placement);
        const out = tab(r, r.c);
        expect(out.prevented).toBe(true);
        expect(out.focused).toBe(r.a);
    });

    test(`${placement}: Shift+Tab from the first control wraps to the last`, () => {
        const r = trapRig(placement);
        const out = tab(r, r.a, true);
        expect(out.prevented).toBe(true);
        expect(out.focused).toBe(r.c);
    });

    test(`${placement}: Tab inside the sheet is left to the browser`, () => {
        const r = trapRig(placement);
        expect(tab(r, r.a).prevented).toBe(false);
        expect(tab(r, r.b, true).prevented).toBe(false);
    });

    test(`${placement}: a control CSS hides is not the last or first stop`, () => {
        const r = trapRig(placement);
        const bedEnd = new FakeEl("button", [], r.dialog.body);
        bedEnd.rendered = false;
        const bedStart = new FakeEl("button", [], r.dialog.body);
        bedStart.rendered = false;
        r.dialog.tabbables = [bedStart, r.a, r.b, r.c, bedEnd];
        const fwd = tab(r, r.c);
        expect(fwd.prevented).toBe(true);
        expect(fwd.focused).toBe(r.a);
        const back = tab(r, r.a, true);
        expect(back.prevented).toBe(true);
        expect(back.focused).toBe(r.c);
    });

    test(`${placement}: disabled and inert controls are skipped`, () => {
        const r = trapRig(placement);
        const off = new FakeEl("button", [], r.dialog.body);
        off.disabled = true;
        const inertHost = new FakeEl("div", [], r.dialog.body);
        inertHost.attrs.add("inert");
        const inside = new FakeEl("button", [], inertHost);
        r.dialog.tabbables = [off, r.a, r.b, r.c, inside];
        expect(tab(r, r.c).focused).toBe(r.a);
        expect(tab(r, r.a, true).focused).toBe(r.c);
    });
}
