/**
 * The recipe page's cook sheet (FigCraft "Recipe · cook", 952930): a servings
 * stepper, what the cook takes as rows (a line the kitchen cannot cover keeps
 * its box, greyed and unticked), who Ate it logs a portion for as a group of
 * person chips, and the two buttons: Cooked it (takes the stock, logs nothing)
 * and Ate it (takes the stock and logs each person who is on a meal in the same
 * transaction, at the portions they saved). There is no Meal row: the api files
 * the meals under the meal the time of day names. Opened from Today's ⋯ on a
 * recipe meal that is already logged ("Recipe · cook, from a logged meal",
 * 967945), only Cooked it shows, and the chips say who that meal was logged for.
 *
 * The recipe's Log sheet (`renderRecipeLogSheet`, "Recipe · log", 963774) logs a
 * recipe for people on a day or a range of days.
 *
 * The preview comes from `previewCookRecipe` (src/domain/stock.ts), the dry run
 * of the cook the confirm route then performs. It sits in one region
 * (`data-fd-cook-region`) that `GET /recipes/:id/cook/preview` re-renders when
 * the stepper moves (src/web/client/v2/cook-sheet.js). Without script the sheet
 * still cooks: the confirm route reads the field, not the preview.
 *
 * The region also carries the preview as a hidden `expected` field. If the
 * kitchen changed between the preview and the confirm, the confirm compares
 * what it is about to take with that field and the toast names the differences.
 */
import type { CookPreview } from "../../../view/lib/stock.js";
import { formatQuantityDisplayParts } from "../../display-quantity.js";
import { chipGroup } from "../../components/v2/chip.js";
import { esc, join, raw, type Html } from "../../components/v2/html.js";
import { icon } from "../../components/v2/icon.js";
import { itemRow } from "../../components/v2/item-row.js";
import { listGroup } from "../../components/v2/list-group.js";
import { menuRow } from "../../components/v2/menu.js";
import { monthPickerLabel } from "../../components/v2/month-picker.js";
import { sheet, sheetSection } from "../../components/v2/sheet.js";
import { stepper } from "../../components/v2/stepper.js";
import { formatFractionAmount } from "./amount-text.js";

export const COOK_SHEET_ID = "fd-recipe-cook-sheet";
const COOK_FORM_ID = "fd-recipe-cook-form";

const SLOT_LABELS: Record<CookSlot, string> = {
    breakfast: "Breakfast",
    lunch: "Lunch",
    dinner: "Dinner",
    snack: "Snack",
};

function slotLabel(slot: CookSlot): string {
    return SLOT_LABELS[slot];
}

export type CookSlot = "breakfast" | "lunch" | "dinner" | "snack";

/** One household member on the cook sheet or the Log sheet. */
export type CookPerson = {
    memberId: string;
    name: string;
    /** The portions their meal holds; the field posts it as `portions_<memberId>`. */
    portions: number;
    /**
     * On: the member is part of the cook or the log (`person`). On the cook sheet
     * opened from a logged meal, on means that meal was logged for them.
     */
    checked: boolean;
};

export type CookSheetView = {
    recipeId: string;
    recipeName: string;
    /** The stepper's value: portions the whole pot yields, or the viewer's choice. */
    servings: number;
    yieldPortions: number;
    /** Null when the preview could not be built (`previewError` says why). */
    preview: CookPreview | null;
    previewError?: string;
    /**
     * Every household member, on or off, with the portions they eat. Ate it logs
     * the ones that are on (a person the api says already has this recipe in a
     * meal today starts off); their portions set the servings the sheet starts
     * with.
     */
    people: readonly CookPerson[];
    /**
     * False when the sheet was opened from a meal that is already logged (Today's
     * ⋯ Cooked it): only Cooked it shows, and nothing is logged twice. The sheet
     * carries it back through a refused confirm.
     */
    ateIt?: boolean;
    /** The day of that meal, kept through a refused confirm. */
    mealDate?: string;
    /** That meal's id: Cooked it posts it so the api counts that meal as cooked. */
    mealId?: string;
    /** The meal that was logged (`ateIt` false): named in the subtitle, kept through a refused confirm. */
    loggedSlot?: CookSlot;
    /** The household's today: how the logged meal's day is named ("today"). */
    today?: string;
    /**
     * The member whose version of the recipe is cooked (and logged); absent
     * cooks the base. The sheet carries it back to the preview and the confirm.
     */
    version?: string;
    /** Where each fridge item the cook takes from is kept, by item id. */
    places?: ReadonlyMap<string, string>;
    /** One per render; the confirm turns it into the meal's idempotency key. */
    submitKey: string;
    /** A failed confirm re-renders the page with the sheet open. */
    open?: boolean;
    error?: string;
};

/** A figure to at most two decimals ("1.6", not 1.5999999999999999). */
function tidy(n: number): number {
    return Math.round(n * 100) / 100;
}

function amountText(amount: number, unit: string): string {
    return formatQuantityDisplayParts(tidy(amount), unit);
}

/* ---- What the confirm compares: the preview as the sheet last showed it ---- */

export type ExpectedCook = {
    /** The servings the preview was for. */
    servings: number;
    lines: {
        id: string;
        name: string;
        unit: string;
        before: number;
        after: number;
    }[];
    short: { name: string; unit: string; amount: number }[];
};

const EXPECTED_MAX_ROWS = 100;

export function serializeExpectedCook(preview: CookPreview): string {
    return JSON.stringify({
        v: preview.totalPortions,
        l: preview.lines.map((line) => [
            line.fromItemId,
            line.displayName,
            line.unit,
            tidy(line.before),
            tidy(line.after),
        ]),
        s: preview.shortfalls.map((short) => [
            short.displayName,
            short.unit,
            tidy(short.amount),
        ]),
    });
}

/** The `expected` field back into data, or null when it is missing or not ours. */
export function parseExpectedCook(text: string): ExpectedCook | null {
    if (!text.trim()) return null;
    let data: unknown;
    try {
        data = JSON.parse(text);
    } catch {
        return null;
    }
    if (typeof data !== "object" || data === null) return null;
    const { v, l, s } = data as { v?: unknown; l?: unknown; s?: unknown };
    if (typeof v !== "number" || !Array.isArray(l) || !Array.isArray(s)) {
        return null;
    }
    if (l.length > EXPECTED_MAX_ROWS || s.length > EXPECTED_MAX_ROWS) {
        return null;
    }
    const lines: ExpectedCook["lines"] = [];
    for (const row of l) {
        if (!Array.isArray(row) || row.length !== 5) return null;
        const [id, name, unit, before, after] = row;
        if (
            typeof id !== "string" ||
            typeof name !== "string" ||
            typeof unit !== "string" ||
            typeof before !== "number" ||
            typeof after !== "number"
        ) {
            return null;
        }
        lines.push({ id, name, unit, before, after });
    }
    const short: ExpectedCook["short"] = [];
    for (const row of s) {
        if (!Array.isArray(row) || row.length !== 3) return null;
        const [name, unit, amount] = row;
        if (
            typeof name !== "string" ||
            typeof unit !== "string" ||
            typeof amount !== "number"
        ) {
            return null;
        }
        short.push({ name, unit, amount });
    }
    return { servings: v, lines, short };
}

/** Amounts closer than this are the same figure (the preview rounds to 2 decimals). */
const SAME_WITHIN = 0.05;

/**
 * Names of the foods whose line differs between what the sheet showed and what
 * the cook is about to take: an item whose amounts moved, one that appeared or
 * vanished, a shortfall that came or went. Empty when they agree, and when the
 * sheet carried no preview for these servings to compare.
 */
export function cookPreviewChanges(
    expected: ExpectedCook | null,
    actual: CookPreview,
): string[] {
    // A sheet whose preview was for other servings than are being cooked (the
    // refresh did not run) has nothing to compare.
    if (!expected || expected.servings !== actual.totalPortions) return [];
    const changed: string[] = [];
    const note = (name: string) => {
        if (!changed.includes(name)) changed.push(name);
    };
    const nowLines = new Map(actual.lines.map((l) => [l.fromItemId, l]));
    const wasIds = new Set(expected.lines.map((l) => l.id));
    for (const was of expected.lines) {
        const now = nowLines.get(was.id);
        if (
            !now ||
            Math.abs(now.before - was.before) > SAME_WITHIN ||
            Math.abs(now.after - was.after) > SAME_WITHIN
        ) {
            note(was.name);
        }
    }
    for (const now of actual.lines) {
        if (!wasIds.has(now.fromItemId)) note(now.displayName);
    }
    const shortKey = (name: string, unit: string) => `${name}\u0000${unit}`;
    const wasShort = new Map(
        expected.short.map((s) => [shortKey(s.name, s.unit), s]),
    );
    const nowShort = new Map(
        actual.shortfalls.map((s) => [shortKey(s.displayName, s.unit), s]),
    );
    for (const [key, was] of wasShort) {
        const now = nowShort.get(key);
        if (!now || Math.abs(now.amount - was.amount) > SAME_WITHIN) {
            note(was.name);
        }
    }
    for (const [key, now] of nowShort) {
        if (!wasShort.has(key)) note(now.displayName);
    }
    return changed;
}

/* ---- Markup ---- */

/** Where each fridge item sits, by item id: the line under what the cook takes. */
export type CookPlaces = ReadonlyMap<string, string>;

/**
 * What the cook takes, as rows: each fridge item it draws from (the amount
 * that leaves, and where it is kept) with a ticked box, then each shortfall
 * in the warning tone with its box greyed and unticked, then the ingredients
 * with no amount to take. Also what the preview endpoint returns, with the
 * preview as a hidden `expected` field the confirm compares.
 */
export function renderCookPreviewRegion(
    preview: CookPreview | null,
    error?: string,
    places?: CookPlaces,
): string {
    const open = `<div class="fd-recipe-cook-region" data-fd-cook-region aria-live="polite">`;
    if (!preview) {
        return `${open}${String(sheetSection({ kind: "message", label: "Takes", text: error ?? "Could not work out what this takes." }))}</div>`;
    }
    // An ingredient the kitchen only partly covers is one row: what it takes,
    // and how much it is short.
    const shortNames = new Set(preview.shortfalls.map((s) => s.displayName));
    const rows = [
        ...preview.lines
            .filter((line) => !shortNames.has(line.displayName))
            .map((line) => {
                const place = places?.get(line.fromItemId);
                return itemRow({
                    title: line.displayName,
                    meta: amountText(line.before - line.after, line.unit),
                    ...(place ? { subtitle: place } : {}),
                    lead: { kind: "done", label: `Takes ${line.displayName}` },
                });
            }),
        ...preview.shortfalls.map((short) => {
            const takes = preview.lines
                .filter((line) => line.displayName === short.displayName)
                .map((line) => amountText(line.before - line.after, line.unit));
            return itemRow({
                title: short.displayName,
                ...(takes.length > 0 ? { meta: takes.join(" + ") } : {}),
                state: "warning",
                subtitle: `${short.unknownFactor ? "May be short" : "Short"} ${amountText(short.amount, short.unit)}`,
                lead: {
                    kind: "checkbox",
                    label: `${short.displayName} is short`,
                    disabled: true,
                },
            });
        }),
        ...preview.unmeasured.map((row) =>
            itemRow({
                title: row.displayName,
                subtitle: "No amount, so nothing is taken",
                lead: {
                    kind: "checkbox",
                    label: `${row.displayName} has no amount`,
                    disabled: true,
                },
            }),
        ),
    ];
    const takes =
        rows.length > 0
            ? sheetSection({
                  kind: "rows",
                  label: "Takes",
                  content: listGroup({ rows, label: "Takes" }),
              })
            : sheetSection({
                  kind: "empty",
                  label: "Takes",
                  text: "Nothing in your kitchen to take.",
              });
    return `${open}${String(takes)}<input type="hidden" name="expected" value="${esc(serializeExpectedCook(preview))}"></div>`;
}

function servingsUnit(servings: number): string {
    return servings === 1 ? "serving" : "servings";
}

function portionsUnit(portions: number): string {
    return portions === 1 ? "portion" : "portions";
}

/** The meals a recipe is logged under, as the Log sheet's Meal row lists them. */
const MEAL_CHOICES: readonly { value: CookSlot; label: string }[] = [
    { value: "breakfast", label: "Breakfast" },
    { value: "lunch", label: "Lunch" },
    { value: "dinner", label: "Dinner" },
    { value: "snack", label: "Snacks" },
];

/**
 * The row's trigger, ending in the chevron the frame draws after "Dinner" (the
 * shared pull-down row draws none). The trigger is the row's first button, ahead
 * of the menu's own items.
 */
function withChevron(row: Html): Html {
    const chevron = `<span class="fd-item-row__trail fd-item-row__chevron" aria-hidden="true">${String(icon("chevron-right"))}</span>`;
    return raw(String(row).replace("</button>", () => `${chevron}</button>`));
}

/** The Meal row: a pull-down, the form's hidden `meal_type` carrying the pick. */
function mealRow(slot: string): Html {
    const chosen =
        MEAL_CHOICES.find((choice) => choice.value === slot) ??
        MEAL_CHOICES[2]!;
    return withChevron(
        menuRow({
            label: "Meal",
            row: { title: "Meal", value: chosen.label },
            field: { name: "meal_type", value: chosen.value },
            items: MEAL_CHOICES.map((choice) => ({
                kind: "checked" as const,
                label: choice.label,
                checked: choice.value === chosen.value,
                value: choice.value,
            })),
        }),
    );
}

function hidden(name: string, value: string): string {
    return `<input type="hidden" name="${esc(name)}" value="${esc(value)}">`;
}

/** How a logged meal's day reads in the subtitle: "today", "yesterday", then "Thu 10 Dec". */
function mealDayWord(day: string, today: string): string {
    const at = new Date(`${day}T00:00:00Z`);
    const now = new Date(`${today}T00:00:00Z`);
    if (Number.isNaN(at.getTime()) || Number.isNaN(now.getTime())) return "";
    const apart = Math.round((at.getTime() - now.getTime()) / 86_400_000);
    if (apart === 0) return "today";
    if (apart === -1) return "yesterday";
    if (apart === 1) return "tomorrow";
    return monthPickerLabel(day, today);
}

/** "Dinner today · Ethan, Sam · only takes stock": what the logged-meal sheet is about. */
function loggedSubtitle(view: CookSheetView): string {
    const meal = [
        view.loggedSlot ? slotLabel(view.loggedSlot) : "",
        view.mealDate && view.today
            ? mealDayWord(view.mealDate, view.today)
            : "",
    ]
        .filter(Boolean)
        .join(" ");
    const names = view.people
        .filter((person) => person.checked)
        .map((person) => person.name)
        .join(", ");
    return [
        meal.charAt(0).toUpperCase() + meal.slice(1),
        names,
        "only takes stock",
    ]
        .filter(Boolean)
        .join(" · ");
}

/**
 * "Ate it logs a portion for": a chip per household member, on for who Ate it
 * logs. A chip is a toggle, so each person also rides in the form as a hidden
 * `person` field (disabled while their chip is off, so it posts nothing) and
 * their saved portion as `portions_<id>`; `client/v2/recipes.js` enables and
 * disables the field as the chip moves, and with no script the sheet posts who
 * it was drawn with.
 */
function ateItPeople(people: readonly CookPerson[]): Html {
    const label = "Ate it logs a portion for";
    const fields = people
        .map(
            (person) =>
                `<input type="hidden" name="person" value="${esc(person.memberId)}" data-fd-cook-person${person.checked ? "" : " disabled"}>${hidden(`portions_${person.memberId}`, String(person.portions))}`,
        )
        .join("");
    return sheetSection({
        kind: "chips",
        label,
        content: join([
            chipGroup({
                label,
                select: "multiple",
                chips: people.map((person) => ({
                    label: person.name,
                    value: person.memberId,
                    selected: person.checked,
                })),
                data: { "fd-cook-people": "" },
            }),
            raw(fields),
        ]),
    });
}

/** "Already logged at Dinner for": who the meal the sheet was opened from was logged for; nothing to press. */
function loggedPeople(view: CookSheetView): Html {
    const label = view.loggedSlot
        ? `Already logged at ${slotLabel(view.loggedSlot)} for`
        : "Already logged for";
    return sheetSection({
        kind: "chips",
        label,
        content: chipGroup({
            label,
            select: "static",
            chips: view.people.map((person) => ({
                label: person.name,
                value: person.memberId,
                selected: person.checked,
            })),
        }),
    });
}

export function renderCookSheet(view: CookSheetView): string {
    const recipeId = esc(view.recipeId);
    const ateIt = view.ateIt !== false;
    const err = view.error
        ? `<p class="fd-recipe-error" role="alert">${esc(view.error)}</p>`
        : "";
    const servings = sheetSection({
        kind: "amount",
        label: "Servings",
        content: stepper({
            name: "servings",
            label: "Servings",
            value: view.servings,
            step: 1,
            inputStep: "any",
            min: Math.min(1, view.yieldPortions),
            unit: servingsUnit(view.servings),
            id: "fd-recipe-cook-servings",
            className: "fd-recipe-cook-stepper",
        }),
    });
    const people = ateIt ? ateItPeople(view.people) : loggedPeople(view);
    const carried = [
        view.version ? hidden("version", view.version) : "",
        ateIt ? "" : hidden("log_only", "1"),
        !ateIt && view.loggedSlot ? hidden("meal_type", view.loggedSlot) : "",
        view.mealDate ? hidden("meal_date", view.mealDate) : "",
        !ateIt && view.mealId ? hidden("meal_id", view.mealId) : "",
    ].join("");
    const body = `<form id="${COOK_FORM_ID}" class="fd-recipe-cook-form" method="post" action="/recipes/${recipeId}/cook/confirm" data-fd-cook-form data-fd-cook-preview-url="/recipes/${recipeId}/cook/preview${view.version ? `/${esc(encodeURIComponent(view.version))}` : ""}">
${err}${String(servings)}
${renderCookPreviewRegion(view.preview, view.previewError, view.places)}
${String(people)}
<input type="hidden" name="submit_key" value="${esc(view.submitKey)}">
${carried}
</form>`;
    const cookedIt = {
        label: "Cooked it",
        type: "submit" as const,
        form: COOK_FORM_ID,
        attrs: { name: "log_meals", value: "0" },
    };
    // Focus parks on the panel: the first field is the stepper, and a focus
    // ring around the number is not in the design. Cooked it comes first in the
    // form's order, so Enter in a field takes the stock and logs nothing.
    return sheet({
        id: COOK_SHEET_ID,
        placement: "dialog",
        header: {
            kind: "title",
            title: `Cook ${view.recipeName}`,
            ...(ateIt ? {} : { subtitle: loggedSubtitle(view) }),
        },
        body: raw(body),
        actions: ateIt
            ? {
                  kind: "pair",
                  cancel: cookedIt,
                  primary: {
                      label: "Ate it",
                      type: "submit",
                      form: COOK_FORM_ID,
                      attrs: { name: "log_meals", value: "1" },
                  },
              }
            : { kind: "single", primary: cookedIt },
        openOnLoad: view.open,
        focus: "panel",
    });
}

/* ---- The Log sheet ---- */

export const RECIPE_LOG_SHEET_ID = "fd-recipe-log-sheet";
const LOG_FORM_ID = "fd-recipe-log-form";

export type RecipeLogSheetView = {
    recipeId: string;
    recipeName: string;
    /** The household's today: where Day starts. */
    today: string;
    date: string;
    /** Blank is just that day. */
    through: string;
    slot: CookSlot;
    people: readonly CookPerson[];
    /** One per render; the log turns it into its retry key. */
    submitKey: string;
    /** A refused log re-renders the page with the sheet open. */
    open?: boolean;
    error?: string;
};

/**
 * A row that reads a day and opens the browser's date picker: the face is an
 * Item row (title, the day in words, a chevron) with a native date input laid
 * over it, as Trends' "Go to a day" does. The input posts the day, so the form
 * works with no script; `client/v2/recipes.js` rewrites the words when a day is
 * picked.
 */
function dayRow(opts: {
    title: string;
    name: string;
    value: string;
    words: string;
    hook: string;
}): Html {
    return itemRow({
        title: opts.title,
        value: opts.words,
        trailing: { kind: "chevron" },
        className: "fd-recipe-log__day",
        overlay: raw(
            `<input class="fd-recipe-log__date" type="date" name="${esc(opts.name)}" value="${esc(opts.value)}" aria-label="${esc(opts.title)}" ${opts.hook}>`,
        ),
    });
}

/**
 * A person's portions stepper. The number input is the field (it posts and takes
 * a typed value); the span in front of the unit shows the same figure with
 * fractions ("1½ portions", as the frame), and `client/v2/recipes.js` keeps it
 * current. The stylesheet shows it only once that script has run, collapsing the
 * input until it is focused, and a tap on the span focuses it (`client/v2/recipes.js`).
 */
function portionsStepper(person: CookPerson): Html {
    const id = `fd-recipe-log-portions-${person.memberId}`;
    const shown = `<span class="fd-recipe-person__shown" aria-hidden="true" data-fd-portions-shown>${esc(formatFractionAmount(person.portions))}</span>`;
    return raw(
        String(
            stepper({
                name: `portions_${person.memberId}`,
                label: `Portions for ${person.name}`,
                value: person.portions,
                step: 0.5,
                inputStep: "any",
                min: 0.5,
                unit: portionsUnit(person.portions),
                id,
                className: "fd-recipe-person-stepper",
            }),
        ).replace(
            '<span class="fd-stepper__unit"',
            () => `${shown}<span class="fd-stepper__unit"`,
        ),
    );
}

/**
 * Who the log is for: one row per household member, a ring (`person`, the
 * member's id) and, while it is ticked, a portions stepper (`portions_<id>`); an
 * unticked row says "Not having it" in the stepper's place (the stylesheet
 * swaps them as the ring is pressed, with no script). The portions post either
 * way, so a row ticked with no script logs what was saved. The route sends every
 * ticked row to the api, which decides who may be logged and at what portions.
 */
function logPeople(people: readonly CookPerson[]): Html {
    const rows = people.map((person) =>
        itemRow({
            title: person.name,
            value: "Not having it",
            className: "fd-recipe-person",
            lead: {
                kind: "checkbox",
                label: `Include ${person.name}`,
                name: "person",
                value: person.memberId,
                checked: person.checked,
            },
            trailing: { kind: "control", html: portionsStepper(person) },
        }),
    );
    return sheetSection({
        kind: "rows",
        label: "People",
        content: listGroup({ rows, label: "People" }),
    });
}

/**
 * The recipe page's "Log <recipe>" sheet (FigCraft "Recipe · log"): the Day,
 * Through (a range of days, "Just that day" for the one) and Meal rows, the
 * People rows, then Log for N. It writes each ticked person an ordinary meal of
 * the recipe on those days, at their own version, and is what planning is: a
 * meal logged ahead. The form posts to `/recipes/:id/log`.
 */
export function renderRecipeLogSheet(view: RecipeLogSheetView): string {
    const err = view.error
        ? `<p class="fd-recipe-error" role="alert">${esc(view.error)}</p>`
        : "";
    const when = sheetSection({
        kind: "rows",
        content: listGroup({
            rows: [
                dayRow({
                    title: "Day",
                    name: "date",
                    value: view.date,
                    words: monthPickerLabel(view.date, view.today),
                    hook: "data-fd-log-day",
                }),
                dayRow({
                    title: "Through",
                    name: "through",
                    value: view.through,
                    words:
                        view.through === ""
                            ? "Just that day"
                            : monthPickerLabel(view.through, view.today),
                    hook: "data-fd-log-through",
                }),
                mealRow(view.slot),
            ],
            label: "When",
        }),
    });
    const going = view.people.filter((person) => person.checked).length;
    const body = `<form id="${LOG_FORM_ID}" class="fd-recipe-log-form" method="post" action="/recipes/${esc(view.recipeId)}/log" data-fd-log-form data-today="${esc(view.today)}">
${err}${String(when)}
${String(logPeople(view.people))}
<input type="hidden" name="submit_key" value="${esc(view.submitKey)}">
</form>`;
    return sheet({
        id: RECIPE_LOG_SHEET_ID,
        placement: "dialog",
        header: { kind: "title", title: `Log ${view.recipeName}` },
        body: raw(body),
        actions: {
            kind: "single",
            primary: {
                label: `Log for ${going}`,
                type: "submit",
                form: LOG_FORM_ID,
                attrs: { "data-fd-log-submit": "" },
            },
        },
        openOnLoad: view.open,
        focus: "panel",
    });
}
