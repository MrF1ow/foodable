import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { nutritionScaleAmount } from "../../../view/lib/food-quantity.js";
import {
    formatLogMacroGrams,
    macrosForLogItem,
} from "../../../view/lib/log-macro-format.js";
import { logResultRow, unitSegmentLabel } from "../../pages/v2/log-sheet.js";
import { macroTiles } from "../../components/v2/macro-tile.js";
import { segmented } from "../../components/v2/segmented.js";

type LogMacroApi = {
    formatLogMacroGrams: (value: number) => string;
    macrosFor: (
        item: Record<string, unknown>,
        amount: number,
        unit: string,
    ) => Record<string, number | null> | null;
    allowedUnits: (item: Record<string, unknown>) => string[];
    itemSubtitle: (item: Record<string, unknown>, kind?: string) => string;
    amountSubtitleLine: (item: Record<string, unknown>) => string;
    openGroceryAddFromLink: () => void;
    openLogFromLink: () => Promise<void>;
    portionLabel: (
        serving: { amount: number; unit: string },
        portions: number,
    ) => string;
    amountAfterUnitChange: (
        prev: string | undefined,
        next: string,
        current: string,
    ) => string;
    recentChipHtml: (item: Record<string, unknown>) => string;
    searchRowHtml: (
        item: Record<string, unknown>,
        kind: string,
        rowIndex: number,
    ) => string;
    searchRowsHtml: (
        rows: { item: Record<string, unknown>; kind: string }[],
        pinned: Record<string, unknown> | null,
    ) => string;
    searchResultRows: (
        data: {
            groups: { kind: string; items: Record<string, unknown>[] }[];
        } | null,
        filter: string,
    ) => { item: Record<string, unknown>; kind: string }[];
    linkedMealFor: (query: string) => Record<string, unknown> | null;
    rebuildUnitChips: (
        form: { querySelector: (sel: string) => unknown },
        units: string[],
        selected: string,
    ) => void;
    isRecipeLink: (text: unknown) => boolean;
    unitSegmentLabel: (unit: string, item?: Record<string, unknown>) => string;
    currentUnit: (
        form: { querySelector: (sel: string) => { value?: string } | null },
        item?: Record<string, unknown>,
    ) => string;
    renderMacroTiles: (
        container: { innerHTML: string } | null,
        m: Record<string, number | null> | null,
    ) => void;
    submitLabelFor: (
        mealType: string | undefined,
        day: string | undefined,
        through: string | undefined,
    ) => string;
    setSubmitLabel: (button: unknown, mealType: string, form: unknown) => void;
    syncWhenRows: (form: unknown, submit: unknown) => void;
    openSheet: (id: string, opener?: unknown) => void;
    renewSubmitKeys: (root: unknown) => void;
};

type ShortcutEvent = {
    defaultPrevented: boolean;
    altKey: boolean;
    shiftKey: boolean;
    metaKey: boolean;
    ctrlKey: boolean;
    key: string;
};

type FakeEl = EventTarget & {
    tagName?: string;
    type?: string;
    disabled?: boolean;
    readOnly?: boolean;
    isContentEditable?: boolean;
    closest?: (sel: string) => FakeEl | null;
    matches?: (sel: string) => boolean;
    classList?: { contains: (c: string) => boolean };
};

type LogKeyboardApi = {
    isEditableTarget: (el: EventTarget | null) => boolean;
    isLogSearchShortcut: (event: ShortcutEvent) => boolean;
    nextSearchRowIndex: (
        current: number,
        count: number,
        direction: 1 | -1,
    ) => number;
    shouldAmountEnterSubmit: (target: EventTarget | null) => boolean;
    amountFormSubmitButton: (
        form: { id?: string; querySelector: (sel: string) => unknown } | null,
        dialog: { querySelector: (sel: string) => unknown } | null,
    ) => unknown;
    createTriggerHandover: (open: (input: unknown, query: string) => void) => {
        input: (event: unknown) => void;
        compositionstart: (event: unknown) => void;
        compositionend: (event: unknown) => void;
    };
    focusTargetAfterClose: (back: unknown, coarse: boolean) => unknown;
};

const docListeners: Array<{ type: string; capture: boolean }> = [];
const onLoadHooks: Array<(root: unknown) => void> = [];
const rootStub = {
    querySelector(sel: string) {
        if (sel === ".fd-shell") return rootStub;
        return null;
    },
    querySelectorAll() {
        return [];
    },
};
const documentStub = {
    querySelector(sel: string) {
        if (sel === ".fd-shell") return rootStub;
        return null;
    },
    getElementById() {
        return null;
    },
    addEventListener(type: string, _fn: unknown, capture?: boolean) {
        docListeners.push({ type, capture: capture === true });
    },
};

const savedDocument = (globalThis as unknown as { document: unknown }).document;
class Element {}
class HTMLElement extends Element {
    tagName = "";
    disabled = false;
    readOnly = false;
    isContentEditable = false;
    closest() {
        return null;
    }
    matches() {
        return false;
    }
    classList = { contains: () => false };
}
class HTMLFormElement extends HTMLElement {
    id = "";
    querySelector() {
        return null;
    }
}
class HTMLButtonElement extends HTMLElement {}
const g = globalThis as typeof globalThis & {
    window?: Record<string, unknown>;
    document?: unknown;
    HTMLDialogElement?: unknown;
    Element?: typeof Element;
    HTMLElement?: typeof HTMLElement;
    HTMLFormElement?: typeof HTMLFormElement;
    HTMLButtonElement?: typeof HTMLButtonElement;
};
g.document = documentStub;
g.Element = Element;
g.HTMLElement = HTMLElement;
g.HTMLFormElement = HTMLFormElement;
g.HTMLButtonElement = HTMLButtonElement;
g.HTMLDialogElement = class HTMLDialogElement extends HTMLElement {};
g.window = {
    location: { pathname: "/", search: "?date=2026-11-10" },
    FOODABLE_EXPOSE_LOG_MACROS: (fn: LogMacroApi) => {
        api = fn;
    },
    FOODABLE_EXPOSE_LOG_KEYBOARD: (fn: LogKeyboardApi) => {
        keyboard = fn;
    },
    FoodableApp: {
        onLoad(fn: (root: unknown) => void) {
            onLoadHooks.push(fn);
        },
    },
};

// Beside this file, so the test reads it from any working folder.
const LOG_SHEET_JS = new URL("./log-sheet.js", import.meta.url);

let api: LogMacroApi;
let keyboard: LogKeyboardApi;
// oxlint-disable-next-line no-eval -- test seam matches other v2 client modules
eval(readFileSync(LOG_SHEET_JS, "utf8"));
onLoadHooks.forEach((fn) => fn(rootStub));
g.document = savedDocument;

test("search sheet fetches on first open when query unchanged", () => {
    const source = readFileSync(LOG_SHEET_JS, "utf8");
    expect(source).toMatch(/let lastQ = null/);
    expect(source).toMatch(/if \(lastQ !== cur\)/);
    expect(source).toMatch(/let fetchSeq = 0/);
    expect(source).toMatch(/if \(seq !== fetchSeq\) return/);
});

test("init binds document capture listeners only once", () => {
    const captureClicks = docListeners.filter(
        (l) => l.type === "click" && l.capture,
    ).length;
    expect(captureClicks).toBe(1);
    const source = readFileSync(LOG_SHEET_JS, "utf8");
    expect(source).toContain("openersBound");
    expect(source).toMatch(/if \(openersBound\) return/);
});

const FOOD = {
    kcal_per_100g: 200,
    protein_per_100g: 10,
    carbs_per_100g: 20,
    fat_per_100g: 5,
    grams_per_ml: null,
    grams_per_each: 50,
};

test("grams scale per 100 g nutrition", () => {
    const m = api.macrosFor(FOOD, 150, "g");
    expect(m).toEqual({
        kcal: 300,
        protein_g: 15,
        carbs_g: 30,
        fat_g: 7.5,
    });
});

test("ml uses grams_per_ml", () => {
    const m = api.macrosFor({ ...FOOD, grams_per_ml: 1.03 }, 100, "ml");
    expect(m?.kcal).toBe(206);
});

test("each uses grams_per_each", () => {
    const m = api.macrosFor(FOOD, 2, "each");
    expect(m?.kcal).toBe(200);
});

test("a unit without a factor is not offered", () => {
    const hints = api.allowedUnits({
        grams_per_ml: null,
        grams_per_each: null,
    });
    expect(hints).toEqual(["g"]);
    expect(api.macrosFor(FOOD, 1, "ml")).toBeNull();
});

// Half & Half: 40 kcal in a 30 ml serving, so 133.3 kcal per 100 ml.
const HALF_AND_HALF = {
    kcal_per_100g: (40 / 30) * 100,
    basis: "100ml",
    serving: { label: "1 tbsp (30 ml)", amount: 30, unit: "ml" },
};

test("ml on a per-100 ml food scales directly, with no density", () => {
    expect(api.macrosFor(HALF_AND_HALF, 30, "ml")?.kcal).toBe(40);
    expect(api.macrosFor(HALF_AND_HALF, 100, "ml")?.kcal).toBe(133.3);
});

test("one portion is the pack serving: 1 portion · 30 ml, 40 kcal", () => {
    expect(api.macrosFor(HALF_AND_HALF, 1, "portion")?.kcal).toBe(40);
    expect(api.portionLabel(HALF_AND_HALF.serving, 1)).toBe(
        "1 portion · 30 ml",
    );
});

test("g and each on a per-100 ml food go through its density, never 1 g = 1 ml", () => {
    const oil = { kcal_per_100g: 800, basis: "100ml", grams_per_ml: 0.92 };
    // 92 g at 0.92 g/ml is 100 ml.
    expect(api.macrosFor(oil, 92, "g")?.kcal).toBe(800);
    expect(api.macrosFor({ ...oil, grams_per_each: 46 }, 2, "each")?.kcal).toBe(
        800,
    );
    // No density: g is not guessed.
    expect(
        api.macrosFor({ kcal_per_100g: 42, basis: "100ml" }, 100, "g"),
    ).toBeNull();
    expect(
        api.macrosFor(
            {
                kcal_per_100g: 42,
                basis: "100ml",
                serving: { label: "x", amount: 250, unit: "g" },
            },
            1,
            "portion",
        ),
    ).toBeNull();
});

test("a pack serving leads the unit chips, and a per-100 ml food offers ml", () => {
    expect(api.allowedUnits(HALF_AND_HALF)).toEqual(["portion", "ml"]);
    expect(api.allowedUnits({ basis: "100ml" })).toEqual(["ml"]);
    expect(api.allowedUnits({ basis: "100ml", grams_per_ml: 0.92 })).toEqual([
        "ml",
        "g",
    ]);
    expect(api.allowedUnits({ serving: { amount: 45, unit: "g" } })).toEqual([
        "portion",
        "g",
    ]);
    // A serving in ml needs a density on a per-100 g food.
    expect(api.allowedUnits({ serving: { amount: 30, unit: "ml" } })).toEqual([
        "g",
    ]);
});

test("recipe pick exposes portion unit only", () => {
    expect(
        api.allowedUnits({
            recipe_id: "r1",
            unit_hints: ["portion"],
        }),
    ).toEqual(["portion"]);
});

test("food with grams_per_ml offers ml", () => {
    expect(
        api.allowedUnits({
            grams_per_ml: 1.03,
            grams_per_each: null,
        }),
    ).toEqual(["g", "ml"]);
});

test("recipe portions use per-portion values", () => {
    const m = api.macrosFor(
        {
            recipe_id: "r1",
            kcal: 400,
            protein_g: 20,
            carbs_g: 30,
            fat_g: 10,
        },
        1.5,
        "portion",
    );
    expect(m).toEqual({
        kcal: 600,
        protein_g: 30,
        carbs_g: 45,
        fat_g: 15,
    });
});

test("history recipe uses per-portion kcal not meal total", () => {
    const m = api.macrosFor(
        {
            recipe_id: "r1",
            kcal: 400,
            protein_g: 20,
            meal_kcal: 800,
            amount: 2,
            unit: "portion",
        },
        2,
        "portion",
    );
    expect(m?.kcal).toBe(800);
});

test("formatLogMacroGrams matches domain helper", () => {
    const drifts: string[] = [];
    for (let i = 0; i <= 2000; i++) {
        const v = i / 20;
        const server = formatLogMacroGrams(v);
        const client = api.formatLogMacroGrams(v);
        if (server !== client) drifts.push(`${v}`);
    }
    expect(drifts).toEqual([]);
});

test("a recent single-food log picks the food; a multi-item log is logged again whole", () => {
    const single = api.recentChipHtml({
        id: "meal-1",
        meal_id: "meal-1",
        name: "Banana",
        food_id: "f-banana",
        meal_kcal: 105,
    });
    expect(single).toContain("data-fd-log-pick");
    expect(single).not.toContain("<form");

    const multi = api.recentChipHtml({
        id: "meal-2",
        meal_id: "meal-2",
        name: "Eggs & toast",
        meal_kcal: 432,
    });
    expect(multi).toContain('<form class="fd-log-recent-form" method="post"');
    expect(multi).toContain('action="/meals/meal-2/again"');
    expect(multi).toContain('name="return_to" value="/?date=2026-11-10"');
    expect(multi).toContain('name="date" value="2026-11-10"');
    expect(multi).toMatch(/name="submit_key" value="[^"]{8,}"/);
    // A second render is a second key: one key is one tap.
    expect(
        api
            .recentChipHtml({ id: "meal-2", meal_id: "meal-2", name: "Eggs" })
            .match(/name="submit_key" value="([^"]+)"/)?.[1],
    ).not.toBe(multi.match(/name="submit_key" value="([^"]+)"/)?.[1]);
    expect(multi).toContain("Eggs &amp; toast");
    expect(multi).toContain("432");
    expect(multi).not.toContain("data-fd-log-pick");

    expect(api.recentChipHtml({ name: "Mystery" })).toBe("");
});

test("only the empty search asks for ten recent logs", () => {
    const src = readFileSync(
        new URL("./log-sheet.js", import.meta.url),
        "utf8",
    );
    expect(src).toContain('const limit = q ? "" : "&limit=10";');
    expect(src).not.toContain('"&online=1" : ""}&limit=10');
});

test("isLogSearchShortcut accepts Meta+K and Control+K, not plain K", () => {
    expect(
        keyboard.isLogSearchShortcut({
            defaultPrevented: false,
            altKey: false,
            shiftKey: false,
            metaKey: true,
            ctrlKey: false,
            key: "k",
        }),
    ).toBe(true);
    expect(
        keyboard.isLogSearchShortcut({
            defaultPrevented: false,
            altKey: false,
            shiftKey: false,
            metaKey: false,
            ctrlKey: true,
            key: "K",
        }),
    ).toBe(true);
    expect(
        keyboard.isLogSearchShortcut({
            defaultPrevented: false,
            altKey: false,
            shiftKey: false,
            metaKey: false,
            ctrlKey: false,
            key: "k",
        }),
    ).toBe(false);
});

function fakeEl(
    tag: string,
    extra: Partial<FakeEl> = {},
): EventTarget & FakeEl {
    return Object.assign(Object.create(HTMLElement.prototype), {
        tagName: tag,
        disabled: false,
        readOnly: false,
        closest: () => null,
        matches: () => false,
        classList: { contains: () => false },
        ...extra,
    });
}

test("isEditableTarget matches real control kinds", () => {
    expect(keyboard.isEditableTarget(null)).toBe(false);
    expect(
        keyboard.isEditableTarget(
            fakeEl("INPUT", { type: "text" }) as EventTarget,
        ),
    ).toBe(true);
    expect(keyboard.isEditableTarget(fakeEl("TEXTAREA") as EventTarget)).toBe(
        true,
    );
    expect(
        keyboard.isEditableTarget(
            fakeEl("DIV", { isContentEditable: true }) as EventTarget,
        ),
    ).toBe(true);
    expect(keyboard.isEditableTarget(fakeEl("BUTTON") as EventTarget)).toBe(
        false,
    );
    expect(
        keyboard.isEditableTarget(
            fakeEl("INPUT", { type: "checkbox" }) as EventTarget,
        ),
    ).toBe(false);
    expect(
        keyboard.isEditableTarget(
            fakeEl("INPUT", { type: "hidden" }) as EventTarget,
        ),
    ).toBe(false);
});

test("shouldAmountEnterSubmit allows amount field and panel, not chips", () => {
    const numberInput = fakeEl("INPUT", {
        matches: (sel) => sel === 'input[type="number"]',
        closest: () => null,
    });
    expect(keyboard.shouldAmountEnterSubmit(numberInput as EventTarget)).toBe(
        true,
    );
    const chip = fakeEl("SPAN", {
        closest: (sel) => (sel === ".fd-chip" ? chip : null),
    });
    expect(keyboard.shouldAmountEnterSubmit(chip as EventTarget)).toBe(false);
    const panel = Object.assign(Object.create(HTMLElement.prototype), {
        classList: { contains: (c: string) => c === "fd-sheet-panel" },
        matches: () => false,
        closest: () => null,
    });
    expect(keyboard.shouldAmountEnterSubmit(panel)).toBe(true);
});

test("amountFormSubmitButton finds submit outside the form", () => {
    const submit = Object.create(HTMLButtonElement.prototype);
    const form = Object.create(HTMLFormElement.prototype);
    form.id = "fd-log-amount-form";
    form.querySelector = () => null;
    const prev = documentStub.querySelector;
    documentStub.querySelector = (sel: string) => {
        if (sel.includes("fd-log-amount-form")) return submit;
        return prev(sel);
    };
    const prevDoc = g.document;
    g.document = documentStub;
    const btn = keyboard.amountFormSubmitButton(
        form as unknown as HTMLFormElement,
        { querySelector: () => null },
    );
    expect(btn).toBe(submit);
    documentStub.querySelector = prev;
    g.document = prevDoc;
});

test("nextSearchRowIndex wraps at the ends", () => {
    expect(keyboard.nextSearchRowIndex(-1, 3, 1)).toBe(0);
    expect(keyboard.nextSearchRowIndex(-1, 3, -1)).toBe(2);
    expect(keyboard.nextSearchRowIndex(0, 3, -1)).toBe(2);
    expect(keyboard.nextSearchRowIndex(2, 3, 1)).toBe(0);
    expect(keyboard.nextSearchRowIndex(1, 3, 1)).toBe(2);
    expect(keyboard.nextSearchRowIndex(0, 0, 1)).toBe(-1);
});

test("rebuildUnitChips writes the small Segmented, the server's markup", () => {
    const slot = { innerHTML: "" };
    const form = {
        querySelector() {
            return slot;
        },
    };
    api.rebuildUnitChips(form, ["g", "ml"], "ml");
    expect(slot.innerHTML).toBe(
        String(
            segmented({
                label: "Unit",
                size: "small",
                name: "unit",
                segments: [
                    { value: "g", label: "g" },
                    { value: "ml", label: "ml", selected: true },
                ],
            }),
        ),
    );
});

test("a piece says what it weighs, the server's label", () => {
    expect(api.unitSegmentLabel("each", { grams_per_each: 174 })).toBe(
        "each · 174 g",
    );
    expect(api.unitSegmentLabel("each", { grams_per_each: 57.25 })).toBe(
        "each · 57.3 g",
    );
    expect(api.unitSegmentLabel("each", {})).toBe("each");
    expect(api.unitSegmentLabel("g", { grams_per_each: 174 })).toBe("g");
    for (const g of [174, 57.25, null, undefined]) {
        expect(api.unitSegmentLabel("each", { grams_per_each: g })).toBe(
            unitSegmentLabel("each", g),
        );
    }
});

test("a food with one unit posts it from a hidden field, not a one-segment control", () => {
    const slot = { innerHTML: "" };
    const form = {
        querySelector() {
            return slot;
        },
    };
    api.rebuildUnitChips(form, ["portion"], "portion");
    expect(slot.innerHTML).toBe(
        '<input type="hidden" name="unit" value="portion">',
    );
    api.rebuildUnitChips(form, [], "g");
    expect(slot.innerHTML).toBe("");
});

test("currentUnit reads the checked segment, then a lone hidden unit, then the food's first", () => {
    const form = (hits: Record<string, string | null>) => ({
        querySelector: (sel: string) =>
            hits[sel] != null ? { value: hits[sel] as string } : null,
    });
    expect(api.currentUnit(form({ 'input[name="unit"]:checked': "ml" }))).toBe(
        "ml",
    );
    expect(
        api.currentUnit(
            form({ 'input[type="hidden"][name="unit"]': "portion" }),
        ),
    ).toBe("portion");
    expect(api.currentUnit(form({}), { unit_hints: ["each", "g"] })).toBe(
        "each",
    );
    expect(api.currentUnit(form({}))).toBe("g");
});

test("the amount sheet's macro tiles are the server's Macro tiles, an unknown figure a dash", () => {
    const box = { innerHTML: "" };
    api.renderMacroTiles(box, {
        kcal: 248,
        protein_g: 46.5,
        carbs_g: null,
        fat_g: 4.95,
    });
    expect(box.innerHTML).toBe(
        String(
            macroTiles({
                label: "This amount",
                tiles: [
                    { kind: "kcal", value: "248" },
                    { kind: "protein", value: "47 g" },
                    { kind: "carbs", value: null },
                    { kind: "fat", value: "5 g" },
                ],
            }),
        ),
    );
});

test("a pasted link is an http(s) address and nothing else", () => {
    expect(api.isRecipeLink("https://hot-thai-kitchen.com/pad-see-ew")).toBe(
        true,
    );
    expect(api.isRecipeLink("  http://a.co/x  ")).toBe(true);
    expect(api.isRecipeLink("chicken")).toBe(false);
    expect(api.isRecipeLink("https://a.co/x and more")).toBe(false);
    expect(api.isRecipeLink("ftp://a.co")).toBe(false);
    expect(api.isRecipeLink("")).toBe(false);
});

describe("result rows are the Item row the server draws", () => {
    // `logResultRow` is the server's row for the preview; the script writes the
    // same markup for live results, so they stay one design.
    const sameRow = (
        item: Record<string, unknown>,
        kind: string,
        subtitle: string,
        score?: number,
    ) => {
        const pick = { ...item, kind };
        const server = String(
            logResultRow(
                {
                    name: String(item.name),
                    subtitle,
                    score,
                    // A past meal opens the log form, not a page.
                    open:
                        kind === "history" ? undefined : (item.open as string),
                    pick,
                },
                2,
            ),
        );
        return { server, client: api.searchRowHtml(item, kind, 2) };
    };

    test("a food that opens and logs", () => {
        const item = {
            name: "Chicken breast, grilled",
            food_id: "f-chicken",
            kcal_per_100g: 165,
            unit_hints: ["g"],
            open: "/foods/f-chicken",
            loggable: true,
        };
        const { server, client } = sameRow(
            item,
            "food",
            "Generic · 165 / 100 g kcal",
        );
        expect(client).toBe(server);
    });

    test("a scored product", () => {
        const item = {
            name: "Chicken noodle soup",
            food_id: "f-soup",
            brand: "Campbell's",
            product_score: 41,
            open: "/foods/f-soup",
            loggable: true,
        };
        const { server, client } = sameRow(item, "food", "Campbell's", 41);
        expect(client).toBe(server);
    });

    test("a past meal that only logs", () => {
        const item = {
            name: "Chicken caesar wrap",
            food_id: "f-wrap",
            log_count: 3,
            meal_kcal: 540,
            open: "/?log=meal:m9",
            loggable: true,
        };
        const { server, client } = sameRow(
            item,
            "history",
            "Logged 3 times · 540 kcal",
        );
        expect(client).toBe(server);
        expect(client).not.toContain("<a ");
    });

    test("a result that cannot be logged is a link with no plus", () => {
        const row = api.searchRowHtml(
            {
                name: "Draft stew",
                recipe_id: "r-draft",
                open: "/recipes/r-draft",
                loggable: false,
            },
            "recipe",
            0,
        );
        expect(row).toContain('href="/recipes/r-draft"');
        expect(row).not.toContain("fd-item-row__add");
        expect(row).not.toContain("data-fd-log-pick");
    });
});

test("switching from or to portion resets the amount, between g and ml it stays", () => {
    // 1 portion must not become 1 ml.
    expect(api.amountAfterUnitChange("portion", "ml", "1")).toBe("100");
    expect(api.amountAfterUnitChange("ml", "portion", "250")).toBe("1");
    expect(api.amountAfterUnitChange("portion", "g", "2")).toBe("100");
    expect(api.amountAfterUnitChange("ml", "g", "250")).toBe("250");
    expect(api.amountAfterUnitChange("g", "ml", "250")).toBe("250");
    expect(api.amountAfterUnitChange(undefined, "ml", "30")).toBe("30");
    expect(api.amountAfterUnitChange("ml", "ml", "30")).toBe("30");
});

test("?add=1 opens the grocery add sheet once and drops the flag", () => {
    class Dialog extends (g.HTMLDialogElement as typeof HTMLElement) {
        open = false;
        showModal() {
            this.open = true;
        }
    }
    const dialog = new Dialog();
    const replaced: string[] = [];
    const win = g.window as Record<string, unknown>;
    const savedLocation = win.location;
    win.location = {
        pathname: "/kitchen/groceries",
        search: "?add=1&store=s1",
        hash: "",
    };
    win.history = {
        state: null,
        replaceState: (_s: unknown, _t: string, url: string) =>
            replaced.push(url),
    };
    const saved = g.document;
    g.document = {
        getElementById: (id: string) =>
            id === "fd-grocery-add" ? dialog : null,
    };
    try {
        api.openGroceryAddFromLink();
        expect(dialog.open).toBe(true);
        expect(replaced).toEqual(["/kitchen/groceries?store=s1"]);
        // Without the flag nothing opens.
        const quiet = new Dialog();
        g.document = { getElementById: () => quiet };
        win.location = { pathname: "/kitchen/groceries", search: "", hash: "" };
        api.openGroceryAddFromLink();
        expect(quiet.open).toBe(false);
    } finally {
        g.document = saved;
        win.location = savedLocation;
    }
});

describe("?log=meal:<id>", () => {
    class Dialog extends (g.HTMLDialogElement as typeof HTMLElement) {
        open = false;
        title = { textContent: "" };
        showModal() {
            this.open = true;
        }
        close() {
            this.open = false;
        }
        querySelector(sel: string) {
            return sel === ".fd-sheet__title" ? this.title : null;
        }
    }

    // The search sheet looks for its input; this one has none.
    (globalThis as Record<string, unknown>).HTMLInputElement = class {};

    async function run(
        search: string,
        respond: () => Promise<unknown>,
    ): Promise<{
        amount: InstanceType<typeof Dialog>;
        searchSheet: InstanceType<typeof Dialog>;
        fetched: string[];
        replaced: string[];
    }> {
        const amount = new Dialog();
        const searchSheet = new Dialog();
        const fetched: string[] = [];
        const replaced: string[] = [];
        const win = g.window as Record<string, unknown>;
        const savedLocation = win.location;
        const savedFetch = (globalThis as Record<string, unknown>).fetch;
        win.location = { pathname: "/", search, hash: "" };
        win.history = {
            state: null,
            replaceState: (_s: unknown, _t: string, url: string) =>
                replaced.push(url),
        };
        (globalThis as Record<string, unknown>).fetch = async (url: string) => {
            fetched.push(url);
            return respond();
        };
        const saved = g.document;
        g.document = {
            getElementById: (id: string) =>
                id === "fd-log-amount"
                    ? amount
                    : id === "fd-log-search"
                      ? searchSheet
                      : null,
            querySelector: () => null,
        };
        try {
            await api.openLogFromLink();
        } finally {
            g.document = saved;
            win.location = savedLocation;
            (globalThis as Record<string, unknown>).fetch = savedFetch;
        }
        return { amount, searchSheet, fetched, replaced };
    }

    const ok = (item: Record<string, unknown>) => async () => ({
        ok: true,
        json: async () => item,
    });

    test("opens the amount form prefilled from the meal and drops the flag", async () => {
        const out = await run(
            "?date=2026-11-10&log=meal:3333",
            ok({
                id: "3333",
                name: "Chili night",
                recipe_id: "recipe-chili",
                amount: 1,
                unit: "portion",
                loggable: true,
            }),
        );
        expect(out.fetched).toEqual(["/api/log/meal/3333"]);
        expect(out.replaced).toEqual(["/?date=2026-11-10"]);
        expect(out.amount.open).toBe(true);
        expect(out.amount.title.textContent).toBe("Chili night");
    });

    test("a meal with no single food opens search on its name instead", async () => {
        const out = await run(
            "?log=meal:3333",
            ok({ id: "3333", name: "Pasta and salad", loggable: true }),
        );
        expect(out.amount.open).toBe(false);
        expect(out.searchSheet.open).toBe(true);
    });

    test("a multi-item meal lands on a search row that logs it again whole", async () => {
        const meal = {
            id: "m1",
            meal_id: "m1",
            name: "Pasta and salad",
            source: "meal",
            unit_hints: [],
            meal_kcal: 640,
            open: "/?log=meal:m1",
            loggable: true,
        };
        const out = await run("?date=2026-11-10&log=meal:m1", ok(meal));
        expect(out.searchSheet.open).toBe(true);
        // The sheet paints the meal's name as a search, so the row it shows is
        // a history result, not an empty-state chip.
        const row = api.searchRowHtml(meal, "history", 0);
        expect(row).toContain('action="/meals/m1/again"');
        expect(row).toContain('name="return_to" value="/?date=2026-11-10"');
        expect(row).toContain('name="date" value="2026-11-10"');
        expect(row).toMatch(/name="submit_key" value="[^"]{8,}"/);
        expect(row).toContain('aria-label="Add Pasta and salad"');
        expect(row).not.toContain("data-fd-log-pick");
        expect(row).not.toContain("data-fd-log-row-pick");
        // Its face opens the meal's own search, by id, never a whole address.
        expect(row).toContain('data-fd-log-row-meal="m1"');
        expect(row).not.toContain("data-fd-log-row-open");
        // A history row with nothing to log again has no add action.
        const bare = api.searchRowHtml(
            { name: "Mystery", source: "meal", loggable: true },
            "history",
            1,
        );
        expect(bare).not.toContain("<form");
        expect(bare).not.toContain("data-fd-log-pick");
    });

    test("the linked meal's row is offered first even when the name search does not reach it", async () => {
        const meal = {
            id: "old",
            meal_id: "old",
            name: "Oatmeal",
            source: "meal",
            unit_hints: [],
            meal_kcal: 300,
            loggable: true,
        };
        const out = await run("?log=meal:old", ok(meal));
        expect(out.searchSheet.open).toBe(true);
        const pinned = api.linkedMealFor("oatmeal ");
        expect(pinned?.meal_id).toBe("old");
        // Twenty newer meals with the same name, none of them the linked one.
        const newer = Array.from({ length: 20 }, (_, i) => ({
            kind: "history",
            item: {
                meal_id: `new${i}`,
                name: "Oatmeal",
                source: "meal",
                unit_hints: [],
                meal_kcal: 500,
                loggable: true,
            },
        }));
        const html = api.searchRowsHtml(newer, pinned);
        expect(html.split('action="/meals/old/again"').length - 1).toBe(1);
        expect(html.indexOf("/meals/old/again")).toBeLessThan(
            html.indexOf("/meals/new0/again"),
        );
        // Another query is not the link's meal.
        expect(api.linkedMealFor("porridge")).toBeNull();
    });

    test("the linked meal's row shows once when the results include it", () => {
        const meal = {
            meal_id: "m1",
            name: "Oatmeal",
            source: "meal",
            unit_hints: [],
            meal_kcal: 300,
            loggable: true,
        };
        const rows = [
            { kind: "history", item: { ...meal, meal_id: "m0" } },
            { kind: "history", item: meal },
        ];
        const html = api.searchRowsHtml(rows, meal);
        expect(html.split('action="/meals/m1/again"').length - 1).toBe(1);
        expect(html.split('action="/meals/m0/again"').length - 1).toBe(1);
        expect(html.indexOf("/meals/m1/again")).toBeLessThan(
            html.indexOf("/meals/m0/again"),
        );
        // No link: rows paint as they came.
        expect(api.searchRowsHtml(rows, null)).not.toContain("undefined");
    });

    test("a meal that is gone opens nothing", async () => {
        const out = await run("?log=meal:3333", async () => ({ ok: false }));
        expect(out.amount.open).toBe(false);
        expect(out.searchSheet.open).toBe(false);
    });

    test("no flag, no fetch", async () => {
        const out = await run("?date=2026-11-10", async () => ({ ok: false }));
        expect(out.fetched).toEqual([]);
        expect(out.replaced).toEqual([]);
    });
});

describe("the Top bar's search field", () => {
    // Stands in for the field's text input and its wrapper.
    class Wrapper extends (g.HTMLElement as typeof HTMLElement) {
        attrs = new Map<string, string>();
        hasAttribute(name: string) {
            return this.attrs.has(name);
        }
        setAttribute(name: string, value: string) {
            this.attrs.set(name, value);
        }
    }
    function field() {
        const wrapper = new Wrapper();
        class FieldInput extends (g.HTMLElement as typeof HTMLElement) {
            value = "";
            override closest(): null {
                return wrapper as unknown as null;
            }
        }
        const input = new FieldInput();
        return { wrapper, input };
    }
    function withInputClass<T>(input: object, body: () => T): T {
        const global = globalThis as Record<string, unknown>;
        const saved = global.HTMLInputElement;
        global.HTMLInputElement = input.constructor;
        try {
            return body();
        } finally {
            global.HTMLInputElement = saved;
        }
    }

    test("plain typing moves the text into the sheet at once", () => {
        const { input } = field();
        const opened: [unknown, string][] = [];
        withInputClass(input, () => {
            const h = keyboard.createTriggerHandover((i, q) =>
                opened.push([i, q]),
            );
            input.value = "n";
            h.input({ target: input, isComposing: false });
        });
        expect(opened).toEqual([[input, "n"]]);
        expect(input.value).toBe("");
    });

    test("an IME composition reaches the sheet once, whole", () => {
        const { input } = field();
        const opened: string[] = [];
        withInputClass(input, () => {
            const h = keyboard.createTriggerHandover((_i, q) => opened.push(q));
            h.compositionstart({ target: input });
            input.value = "n";
            h.input({ target: input, isComposing: true });
            input.value = "日本";
            h.input({ target: input, isComposing: true });
            expect(opened).toEqual([]);
            expect(input.value).toBe("日本");
            h.compositionend({ target: input });
            // Safari's input after compositionend finds the field empty.
            h.input({ target: input, isComposing: false });
        });
        expect(opened).toEqual(["日本"]);
        expect(input.value).toBe("");
    });

    test("typing after a composition hands over as before", () => {
        const { input } = field();
        const opened: string[] = [];
        withInputClass(input, () => {
            const h = keyboard.createTriggerHandover((_i, q) => opened.push(q));
            h.compositionstart({ target: input });
            input.value = "日";
            h.compositionend({ target: input });
            input.value = "a";
            h.input({ target: input, isComposing: false });
        });
        expect(opened).toEqual(["日", "a"]);
    });

    test("a touch screen returns focus to the wrapper, a fine pointer to the input", () => {
        const { wrapper, input } = field();
        withInputClass(input, () => {
            expect(keyboard.focusTargetAfterClose(input, false)).toBe(input);
            expect(wrapper.attrs.has("tabindex")).toBe(false);
            expect(keyboard.focusTargetAfterClose(input, true)).toBe(wrapper);
            expect(wrapper.attrs.get("tabindex")).toBe("-1");
        });
    });

    test("a trigger that is not the text input keeps focus on a touch screen too", () => {
        const { input } = field();
        const link = new (g.HTMLElement as typeof HTMLElement)();
        withInputClass(input, () => {
            expect(keyboard.focusTargetAfterClose(link, true)).toBe(link);
        });
    });
});

test("the submit button names a range's days, both ends counted", () => {
    expect(api.submitLabelFor("dinner", "2027-01-05", "2027-01-09")).toBe(
        "Add to dinner · 5 days",
    );
    expect(api.submitLabelFor("snack", "2026-12-30", "2027-01-01")).toBe(
        "Add to snacks · 3 days",
    );
});

test("one day, a backwards range or no Through leaves the plain label", () => {
    expect(api.submitLabelFor("lunch", "2027-01-05", "")).toBe("Add to lunch");
    expect(api.submitLabelFor("lunch", "2027-01-05", "2027-01-05")).toBe(
        "Add to lunch",
    );
    expect(api.submitLabelFor("lunch", "2027-01-05", "2027-01-04")).toBe(
        "Add to lunch",
    );
    expect(api.submitLabelFor(undefined, undefined, undefined)).toBe(
        "Add to dinner",
    );
});

type StubInput = { value: string; min?: string };

function whenForm(day: string, through: string, meal: string) {
    const inputs: Record<string, StubInput> = {
        day: { value: day },
        through: { value: through },
    };
    return {
        inputs,
        querySelector(sel: string) {
            const named = /^\[name="(\w+)"\]$/.exec(sel);
            if (named) return inputs[named[1]!] ?? null;
            if (sel === 'input[name="meal_type"]:checked')
                return { value: meal };
            return null;
        },
    };
}

test("changing Day or Through relabels the button and holds Through to Day or later", () => {
    const form = whenForm("2027-01-05", "2027-01-08", "dinner");
    const label = { textContent: "Add to dinner" };
    const button = {
        querySelector: (sel: string) =>
            sel === ".fd-btn__label" ? label : null,
    };
    api.syncWhenRows(form, button);
    expect(label.textContent).toBe("Add to dinner · 4 days");
    expect(form.inputs.through!.min).toBe("2027-01-05");
    form.inputs.day!.value = "2027-01-07";
    api.syncWhenRows(form, button);
    expect(label.textContent).toBe("Add to dinner · 2 days");
    expect(form.inputs.through!.min).toBe("2027-01-07");
});

describe("a sheet never reuses a spent submit key", () => {
    const spent = "11111111-1111-4111-8111-111111111111";
    function sheetWithKey() {
        const input = { value: spent };
        const dialog = Object.assign(
            new (g.HTMLDialogElement as new () => object)(),
            {
                open: false,
                showModal() {
                    this.open = true;
                },
                querySelectorAll(sel: string) {
                    return sel === "[data-fd-log-submit-key]" ? [input] : [];
                },
            },
        );
        return { input, dialog };
    }

    test("opening the sheet mints a fresh key", () => {
        const { input, dialog } = sheetWithKey();
        g.document = {
            ...documentStub,
            getElementById: (id: string) =>
                id === "fd-log-amount" ? dialog : null,
        };
        try {
            api.openSheet("fd-log-amount");
        } finally {
            g.document = savedDocument;
        }
        expect(dialog.open).toBe(true);
        expect(input.value).not.toBe(spent);
        expect(input.value).toMatch(/^[0-9a-z-]{16,}$/);
    });

    test("two openings get two different keys", () => {
        const { input, dialog } = sheetWithKey();
        api.renewSubmitKeys(dialog);
        const first = input.value;
        api.renewSubmitKeys(dialog);
        expect(first).not.toBe(spent);
        expect(input.value).not.toBe(first);
    });
});

// ---- the weight rule of a food whose numbers are one serving's, in each copy

type RuleItem = {
    grams_per_each: number | null;
    grams_per_ml: number | null;
    basis: "100g" | "100ml" | null;
    per_serving: boolean;
    serving?: { label: string; amount: number; unit: "g" | "ml" };
};

const burritoItem = (over: Partial<RuleItem> = {}): RuleItem => ({
    grams_per_each: null,
    grams_per_ml: null,
    basis: null,
    per_serving: true,
    ...over,
});

// What an amount of a food with 850 kcal in its numbers comes to, and the amount
// its numbers scale by (100 is one serving, or 100 g). The cases are written out,
// never worked out by the rule they test.
const WEIGHT_RULE: Array<{
    name: string;
    item: RuleItem;
    amount: number;
    unit: string;
    scale: number | null;
    kcal: number | null;
}> = [
    {
        name: "2 each of a serving with no weight is twice its numbers",
        item: burritoItem(),
        amount: 2,
        unit: "each",
        scale: 200,
        kcal: 1700,
    },
    {
        name: "2 each of a serving with a weight typed on it is still twice its numbers",
        item: burritoItem({ grams_per_each: 340 }),
        amount: 2,
        unit: "each",
        scale: 200,
        kcal: 1700,
    },
    {
        name: "a quarter each is a quarter of its numbers",
        item: burritoItem({ grams_per_each: 340 }),
        amount: 0.25,
        unit: "each",
        scale: 25,
        kcal: 212.5,
    },
    {
        name: "each of a serving counted per 100 ml is the count too",
        item: burritoItem({ basis: "100ml", grams_per_ml: 1.03 }),
        amount: 2,
        unit: "each",
        scale: 200,
        kcal: 1700,
    },
    {
        name: "300 g of a serving is unknown",
        item: burritoItem({ grams_per_each: 340 }),
        amount: 300,
        unit: "g",
        scale: null,
        kcal: null,
    },
    {
        name: "300 ml of a serving is unknown, density or not",
        item: burritoItem({ grams_per_ml: 1.03 }),
        amount: 300,
        unit: "ml",
        scale: null,
        kcal: null,
    },
    {
        name: "300 ml of a serving counted per 100 ml is unknown",
        item: burritoItem({ basis: "100ml" }),
        amount: 300,
        unit: "ml",
        scale: null,
        kcal: null,
    },
    {
        name: "a unit the table does not know is unknown",
        item: burritoItem(),
        amount: 1,
        unit: "serving",
        scale: null,
        kcal: null,
    },
    {
        name: "a portion of a serving is unknown",
        item: burritoItem({
            serving: { label: "30 g", amount: 30, unit: "g" },
        }),
        amount: 1,
        unit: "portion",
        scale: null,
        kcal: null,
    },
    {
        name: "300 g of a food counted per 100 g is 2,550",
        item: burritoItem({ per_serving: false, grams_per_each: 340 }),
        amount: 300,
        unit: "g",
        scale: 300,
        kcal: 2550,
    },
    {
        name: "2 each of a food counted per 100 g is by its weight per piece",
        item: burritoItem({ per_serving: false, grams_per_each: 340 }),
        amount: 2,
        unit: "each",
        scale: 680,
        kcal: 5780,
    },
    {
        name: "each of a food counted per 100 g with no weight per piece is unknown",
        item: burritoItem({ per_serving: false }),
        amount: 2,
        unit: "each",
        scale: null,
        kcal: null,
    },
];

describe("a food whose numbers are one serving's, through every copy of the rule", () => {
    for (const row of WEIGHT_RULE) {
        test(row.name, () => {
            const numbers = {
                kcal_per_100g: 850,
                protein_per_100g: 35,
                carbs_per_100g: 90,
                fat_per_100g: 38,
            };
            const item = { ...numbers, ...row.item };
            // The browser's copy, the page's copy and the shared function agree.
            expect(
                api.macrosFor(item, row.amount, row.unit)?.kcal ?? null,
            ).toBe(row.kcal);
            expect(
                macrosForLogItem(item, row.amount, row.unit)?.kcal ?? null,
            ).toBe(row.kcal);
            expect(
                nutritionScaleAmount(
                    { amount: row.amount, unit: row.unit },
                    {
                        gramsPerEach: row.item.grams_per_each,
                        gramsPerMl: row.item.grams_per_ml,
                        nutritionBasis: row.item.basis,
                        perServing: row.item.per_serving,
                    },
                ),
            ).toBe(row.scale);
        });
    }
});

describe("a food whose numbers are one serving's, in the words and the units", () => {
    const burrito = {
        name: "Burrito",
        food_id: "f-burrito",
        kcal_per_100g: 850,
        per_serving: true,
    };

    test("its only unit is each, with or without the server's hints", () => {
        expect(api.allowedUnits(burrito)).toEqual(["each"]);
        expect(api.allowedUnits({ ...burrito, unit_hints: ["each"] })).toEqual([
            "each",
        ]);
        // Whatever else the row holds: a weight, a density, a pack serving, ml.
        expect(
            api.allowedUnits({
                ...burrito,
                grams_per_each: 250,
                grams_per_ml: 1.1,
                basis: "100ml",
                serving: { label: "1 tub (30 g)", amount: 30, unit: "g" },
            }),
        ).toEqual(["each"]);
        // Under a usual product with numbers the mark is gone: its units apply.
        expect(
            api.allowedUnits({
                ...burrito,
                per_serving: false,
                grams_per_each: 250,
            }),
        ).toEqual(["g", "each"]);
    });

    test("a food row says per serving and never per 100 g", () => {
        expect(api.itemSubtitle(burrito, "food")).toBe(
            "Generic · 850 kcal per serving",
        );
        expect(api.itemSubtitle({ ...burrito, brand: "Corner" }, "off")).toBe(
            "Corner · 850 kcal per serving",
        );
        expect(
            api.itemSubtitle(
                { ...burrito, stock_amount: 2, stock_unit: "each" },
                "stock",
            ),
        ).toBe("In your fridge · 2 each · 850 kcal per serving");
        expect(api.amountSubtitleLine(burrito)).toBe(
            "Generic · 850 kcal per serving",
        );
        expect(api.amountSubtitleLine({ ...burrito, brand: "Corner" })).toBe(
            "Corner · 850 kcal per serving",
        );
    });

    test("a food counted per 100 g or 100 ml reads as it did", () => {
        const plain = { name: "Rice", food_id: "f-rice", kcal_per_100g: 130 };
        expect(api.itemSubtitle(plain, "food")).toBe(
            "Generic · 130 / 100 g kcal",
        );
        expect(api.itemSubtitle({ ...plain, per_serving: false }, "food")).toBe(
            "Generic · 130 / 100 g kcal",
        );
        expect(api.itemSubtitle({ ...plain, basis: "100ml" }, "food")).toBe(
            "Generic · 130 / 100 ml kcal",
        );
        expect(api.amountSubtitleLine(plain)).toBe(
            "Generic · 130 kcal per 100 g",
        );
        expect(api.amountSubtitleLine({ ...plain, brand: "Uncle Ben's" })).toBe(
            "Uncle Ben's · 130 kcal per 100 g",
        );
    });
});

describe("a quick-logged food's rows on screen", () => {
    const BURRITO = "food-burrito";
    const logged = {
        id: "meal-new",
        name: "Burrito",
        source: "history",
        meal_id: "meal-new",
        meal_kcal: 850,
        quick_food_id: BURRITO,
        unit_hints: [],
        loggable: true,
    };
    const food = {
        id: BURRITO,
        name: "Burrito",
        food_id: BURRITO,
        source: "household",
        kcal_per_100g: 850,
        per_serving: true,
        unit_hints: ["each"],
        loggable: true,
    };
    const stock = {
        id: "stock-burrito",
        name: "Burrito",
        food_id: BURRITO,
        source: "fridge",
        stock_amount: 2,
        stock_unit: "each",
        unit_hints: ["each"],
        loggable: true,
    };
    const other = {
        id: "food-soup",
        name: "Burrito soup",
        food_id: "food-soup",
        source: "household",
        unit_hints: ["g"],
        loggable: true,
    };
    const recipe = {
        id: "recipe-1",
        name: "Burrito bowl",
        recipe_id: "recipe-1",
        source: "recipe",
        unit_hints: ["portion"],
        loggable: true,
    };
    const data = {
        groups: [
            { kind: "food", items: [food, other] },
            { kind: "recipe", items: [recipe] },
            { kind: "history", items: [logged] },
            { kind: "stock", items: [stock] },
        ],
    };
    const names = (
        rows: { item: Record<string, unknown>; kind: string }[],
    ): string[] => rows.map((r) => `${r.kind}:${r.item.id}`);

    test("All: the logged row stands for the food and for its stock", () => {
        expect(names(api.searchResultRows(data, "All"))).toEqual([
            "food:food-soup",
            "recipe:recipe-1",
            "history:meal-new",
        ]);
    });

    test("Foods and My foods have no logged rows, so the food and its stock show", () => {
        expect(names(api.searchResultRows(data, "Foods"))).toEqual([
            "food:food-burrito",
            "food:food-soup",
            "stock:stock-burrito",
        ]);
        expect(names(api.searchResultRows(data, "My foods"))).toEqual([
            "food:food-burrito",
            "food:food-soup",
            "stock:stock-burrito",
        ]);
    });

    test("Recipes shows the recipes alone", () => {
        expect(names(api.searchResultRows(data, "Recipes"))).toEqual([
            "recipe:recipe-1",
        ]);
    });

    test("where the list's limit left the logged row out, the food and its stock show", () => {
        const cut = {
            groups: [
                { kind: "food", items: [food, other] },
                { kind: "stock", items: [stock] },
            ],
        };
        expect(names(api.searchResultRows(cut, "All"))).toEqual([
            "food:food-burrito",
            "food:food-soup",
            "stock:stock-burrito",
        ]);
    });

    test("only the food of the logged row goes: another food, the same name or not, stays", () => {
        const rows = api.searchResultRows(data, "All");
        expect(names(rows)).toContain("food:food-soup");
        const twin = {
            groups: [
                {
                    kind: "food",
                    items: [{ ...food, id: "food-twin", food_id: "food-twin" }],
                },
                { kind: "history", items: [logged] },
            ],
        };
        expect(names(api.searchResultRows(twin, "All"))).toEqual([
            "food:food-twin",
            "history:meal-new",
        ]);
    });

    test("a logged row with no quick food (the mark has gone) hides nothing", () => {
        const gone = {
            groups: [
                { kind: "food", items: [food] },
                {
                    kind: "history",
                    items: [{ ...logged, quick_food_id: null }],
                },
                { kind: "stock", items: [stock] },
            ],
        };
        expect(names(api.searchResultRows(gone, "All"))).toEqual([
            "food:food-burrito",
            "history:meal-new",
            "stock:stock-burrito",
        ]);
    });

    test("a query that matches only the food leaves its row, and one that matches only the meal leaves the meal", () => {
        const onlyFood = { groups: [{ kind: "food", items: [food] }] };
        expect(names(api.searchResultRows(onlyFood, "All"))).toEqual([
            "food:food-burrito",
        ]);
        const onlyMeal = { groups: [{ kind: "history", items: [logged] }] };
        expect(names(api.searchResultRows(onlyMeal, "All"))).toEqual([
            "history:meal-new",
        ]);
    });

    test("no results at all is no rows, and a group that empties leaves nothing behind", () => {
        expect(api.searchResultRows(null, "All")).toEqual([]);
        expect(api.searchResultRows({ groups: [] }, "All")).toEqual([]);
        const emptied = {
            groups: [
                { kind: "food", items: [food] },
                { kind: "history", items: [logged] },
            ],
        };
        expect(names(api.searchResultRows(emptied, "All"))).toEqual([
            "history:meal-new",
        ]);
        // The painted list is the one row, not a row and an empty heading.
        const html = api.searchRowsHtml(
            api.searchResultRows(emptied, "All"),
            null,
        );
        expect(html.match(/<li /g)).toHaveLength(1);
    });
});
