import { describe, expect, test } from "bun:test";
import type { CookPreview } from "../../../view/lib/stock.js";
import {
    COOK_SHEET_ID,
    RECIPE_LOG_SHEET_ID,
    cookPreviewChanges,
    parseExpectedCook,
    renderCookPreviewRegion,
    renderCookSheet,
    renderRecipeLogSheet,
    serializeExpectedCook,
    type CookPerson,
    type CookSheetView,
    type RecipeLogSheetView,
} from "./recipes-page-cook.js";

function preview(over: Partial<CookPreview> = {}): CookPreview {
    return {
        totalPortions: 2,
        lines: [
            {
                foodId: "f-salmon",
                displayName: "Salmon",
                fromItemId: "i-salmon",
                unit: "lb",
                before: 1,
                after: 0,
            },
            {
                foodId: "f-rice",
                displayName: "Jasmine rice",
                fromItemId: "i-rice",
                unit: "lb",
                before: 2,
                after: 1.6,
            },
            {
                foodId: "f-lemon",
                displayName: "Lemon",
                fromItemId: "i-lemon",
                unit: "each",
                before: 3,
                after: 2,
            },
        ],
        movements: [],
        shortfalls: [],
        unmeasured: [],
        ...over,
    };
}

const PEOPLE: CookPerson[] = [
    { memberId: "u-ethan", name: "Ethan", portions: 1, checked: true },
    { memberId: "u-mia", name: "Mia", portions: 1.5, checked: true },
    { memberId: "u-sam", name: "Sam", portions: 1, checked: false },
];

function view(over: Partial<CookSheetView> = {}): CookSheetView {
    return {
        recipeId: "r1",
        recipeName: "Salmon, rice & spinach",
        servings: 2,
        yieldPortions: 2,
        preview: preview(),
        people: PEOPLE,
        places: new Map([
            ["i-salmon", "Fridge"],
            ["i-rice", "Pantry"],
        ]),
        submitKey: "key-1",
        ...over,
    };
}

/** The rows of a region, one string each. */
function rows(html: string): string[] {
    return html
        .split('<li class="fd-item-row')
        .slice(1)
        .map((row) => row.slice(0, row.indexOf("</li>")));
}

describe("renderCookPreviewRegion", () => {
    test("lists each ingredient the cook takes with the amount that leaves and where it is kept, ticked", () => {
        const html = renderCookPreviewRegion(
            preview(),
            undefined,
            new Map([
                ["i-salmon", "Fridge"],
                ["i-rice", "Pantry"],
            ]),
        );
        expect(html).toContain("Takes");
        expect(html).toContain("data-fd-cook-region");
        const [salmon, rice, lemon] = rows(html);
        expect(salmon).toContain(">Salmon<");
        expect(salmon).toContain(">1 lb<");
        expect(salmon).toContain(">Fridge<");
        expect(rice).toContain(">0.4 lb<");
        expect(rice).toContain(">Pantry<");
        // An item with no known place has no second line, and a unit-less amount is a count.
        expect(lemon).toContain(">1<");
        expect(lemon).not.toContain("fd-item-row__subtitle");
        // Ticked, and nothing to press: it is not a form field.
        for (const row of [salmon, rice, lemon]) {
            expect(row).toContain("fd-item-row__done");
            expect(row).not.toContain("<input");
        }
    });

    test("a shortfall keeps its box, greyed and unticked, with its words in the warning tone", () => {
        const html = renderCookPreviewRegion(
            preview({
                shortfalls: [
                    {
                        foodId: "f-spinach",
                        displayName: "Baby spinach",
                        amount: 100,
                        unit: "g",
                        unknownFactor: false,
                    },
                    {
                        foodId: "f-garlic",
                        displayName: "Garlic",
                        amount: 2,
                        unit: "each",
                        unknownFactor: true,
                    },
                ],
            }),
        );
        const spinach = rows(html).find((row) => row.includes("Baby spinach"))!;
        expect(spinach).toContain("fd-item-row--warning");
        expect(spinach).toContain("Short 100 g");
        const box = spinach.match(/<input[^>]*type="checkbox"[^>]*>/)![0];
        expect(box).toContain("disabled");
        expect(box).not.toContain("checked");
        const garlic = rows(html).find((row) => row.includes("Garlic"))!;
        expect(garlic).toContain("May be short 2");
        expect(garlic).toMatch(/<input[^>]*type="checkbox"[^>]*disabled/);
    });

    test("a partly stocked ingredient is one Takes row: what it takes and how short it is", () => {
        const html = renderCookPreviewRegion(
            preview({
                shortfalls: [
                    {
                        foodId: "f-lemon",
                        displayName: "Lemon",
                        amount: 2,
                        unit: "each",
                        unknownFactor: false,
                    },
                ],
            }),
        );
        const lemons = rows(html).filter((row) => row.includes("Lemon"));
        expect(lemons).toHaveLength(1);
        expect(lemons[0]).toContain("fd-item-row--warning");
        expect(lemons[0]).toContain("Short 2");
        expect(lemons[0]).toContain('fd-item-row__meta">1</span>');
        const box = lemons[0]!.match(/<input[^>]*type="checkbox"[^>]*>/)![0];
        expect(box).toContain("disabled");
        expect(box).not.toContain("checked");
    });

    test("an ingredient with no amount is a greyed row, not silently dropped", () => {
        const html = renderCookPreviewRegion(
            preview({
                unmeasured: [
                    { foodId: "f-salt", displayName: "Salt" },
                    { foodId: null, displayName: "Pepper" },
                ],
            }),
        );
        for (const name of ["Salt", "Pepper"]) {
            const row = rows(html).find((r) => r.includes(`>${name}<`))!;
            expect(row).toContain("No amount, so nothing is taken");
            expect(row).toMatch(/<input[^>]*type="checkbox"[^>]*disabled/);
        }
    });

    test("says so when nothing leaves the kitchen", () => {
        const html = renderCookPreviewRegion(preview({ lines: [] }));
        expect(html).toContain("Nothing in your kitchen to take");
    });

    test("a preview that could not be built says why", () => {
        const html = renderCookPreviewRegion(null, "Unknown food.");
        expect(html).toContain("data-fd-cook-region");
        expect(html).toContain("Unknown food.");
        expect(html).not.toContain('name="expected"');
    });

    test("escapes names", () => {
        const html = renderCookPreviewRegion(
            preview({
                lines: [
                    {
                        foodId: "f",
                        displayName: "<b>Bad</b>",
                        fromItemId: "i",
                        unit: "g",
                        before: 5,
                        after: 0,
                    },
                ],
            }),
        );
        expect(html).not.toContain("<b>Bad</b>");
        expect(html).toContain("&lt;b&gt;Bad&lt;/b&gt;");
    });

    test("carries the preview as the expected state the confirm compares", () => {
        const p = preview();
        const html = renderCookPreviewRegion(p);
        expect(html).toContain('name="expected"');
        const raw = /name="expected" value="([^"]*)"/.exec(html)?.[1] ?? "";
        const text = raw.replaceAll("&quot;", '"');
        expect(parseExpectedCook(text)).toEqual(
            parseExpectedCook(serializeExpectedCook(p)),
        );
    });
});

describe("renderCookSheet", () => {
    test("is a dialog with servings, what it takes and the Cooked it and Ate it buttons", () => {
        const html = renderCookSheet(view());
        expect(html).toContain(`id="${COOK_SHEET_ID}"`);
        expect(html).toContain('action="/recipes/r1/cook/confirm"');
        expect(html).toContain("Cook Salmon, rice &amp; spinach");
        expect(html).toContain('name="servings"');
        expect(html).toContain('value="2"');
        expect(html).toContain('name="submit_key" value="key-1"');
        expect(html).toContain('form="fd-recipe-cook-form"');
        expect(html).toContain("data-fd-cook-form");
        // The old one-person log chips and the single Cook button are gone.
        expect(html).not.toContain("log_serving");
        expect(html).not.toContain("Log a portion for");
        expect(html).not.toContain(">Cook</span>");
    });

    test("follows Recipe · cook: Servings, Takes, who Ate it logs for, then the buttons, and no Meal row", () => {
        const html = renderCookSheet(view());
        const label = (text: string) =>
            html.indexOf(`<h3 class="fd-sheet__label">${text}</h3>`);
        const labels = [
            label("Servings"),
            label("Takes"),
            label("Ate it logs a portion for"),
        ];
        expect(labels.every((at) => at >= 0)).toBe(true);
        expect(labels).toEqual([...labels].sort((a, b) => a - b));
        expect(html.indexOf(">Cooked it</span>")).toBeGreaterThan(labels[2]!);
        expect(html.indexOf(">Ate it</span>")).toBeGreaterThan(
            html.indexOf(">Cooked it</span>"),
        );
        // The meal is the api's to choose (the time of day), so the sheet has no row for it.
        expect(html).not.toContain('<h3 class="fd-sheet__label">Meal</h3>');
        expect(html).not.toContain("meal_type");
        // No per-person rows with a box and a stepper any more.
        expect(html).not.toContain('<h3 class="fd-sheet__label">People</h3>');
        expect(html).not.toContain(
            'type="checkbox" class="fd-item-row__check-input"',
        );
        expect(html).not.toContain("Portions for");
    });

    test("Cooked it takes the stock and logs nothing; Ate it also logs the ticked people", () => {
        const html = renderCookSheet(view());
        const cooked =
            /name="log_meals" value="0"[^>]*>|<[^>]*name="log_meals" value="0"/.exec(
                html,
            );
        expect(cooked).not.toBeNull();
        expect(html).toContain('name="log_meals"');
        expect(html).toMatch(/name="log_meals" value="1"/);
        expect(html).toContain(">Cooked it</span>");
        expect(html).toContain(">Ate it</span>");
        // Cooked it is first in the form's order, so Enter in a field logs nothing.
        expect(html.indexOf('value="0"')).toBeLessThan(
            html.indexOf('name="log_meals" value="1"'),
        );
    });

    test("a chip per household member, on for who is ticked", () => {
        const html = renderCookSheet(view());
        const chips = [
            ...html.matchAll(
                /<button type="button" class="fd-pill-chip( fd-pill-chip--on)?" aria-pressed="(true|false)" data-value="([^"]+)"><span class="fd-pill-chip__label">([^<]*)<\/span>/g,
            ),
        ].map((m) => [m[3], m[4], m[2], m[1] !== undefined]);
        expect(chips).toEqual([
            ["u-ethan", "Ethan", "true", true],
            ["u-mia", "Mia", "true", true],
            ["u-sam", "Sam", "false", false],
        ]);
        expect(html).toContain(
            'role="group" aria-label="Ate it logs a portion for" data-fd-chips="multiple"',
        );
    });

    test("each person's saved portion rides in a hidden field, and the form posts only who is on", () => {
        const html = renderCookSheet(view());
        expect(html).toContain(
            '<input type="hidden" name="person" value="u-ethan" data-fd-cook-person>',
        );
        expect(html).toContain(
            '<input type="hidden" name="person" value="u-mia" data-fd-cook-person>',
        );
        // Off: the field is there for the chip to turn on, and posts nothing while disabled.
        expect(html).toContain(
            '<input type="hidden" name="person" value="u-sam" data-fd-cook-person disabled>',
        );
        for (const [id, portions] of [
            ["u-ethan", "1"],
            ["u-mia", "1.5"],
            ["u-sam", "1"],
        ]) {
            expect(html).toContain(
                `<input type="hidden" name="portions_${id}" value="${portions}">`,
            );
        }
    });

    test("a sheet opened from Today's Cooked it posts the meal's id; one opened from Recipes, or Ate it, posts none", () => {
        const MEAL = "8f14e45f-ceea-467a-9575-1f5d1a1c8c10";
        const fromToday = renderCookSheet(
            view({
                ateIt: false,
                mealDate: "2026-12-12",
                today: "2026-12-12",
                loggedSlot: "dinner",
                mealId: MEAL,
            }),
        );
        expect(fromToday).toContain(`name="meal_id" value="${MEAL}"`);
        expect(renderCookSheet(view())).not.toContain('name="meal_id"');
        expect(renderCookSheet(view({ mealId: MEAL }))).not.toContain(
            'name="meal_id"',
        );
    });

    test("a sheet opened for a meal already logged shows who it was logged for after Takes and has only Cooked it", () => {
        const html = renderCookSheet(
            view({
                ateIt: false,
                mealDate: "2026-12-12",
                today: "2026-12-12",
                loggedSlot: "dinner",
                people: PEOPLE.map((p) => ({
                    ...p,
                    checked: p.memberId !== "u-sam",
                })),
            }),
        );
        expect(html).toContain(">Cooked it</span>");
        expect(html).not.toContain(">Ate it</span>");
        expect(html).toContain('name="log_only" value="1"');
        expect(html).toContain('name="meal_date" value="2026-12-12"');
        expect(html).toContain('name="meal_type" value="dinner"');
        // Nothing is logged, so no person is posted and there is no chip to press.
        expect(html).not.toContain('name="person"');
        expect(html).not.toContain("data-fd-chips");
        expect(html).not.toContain("Ate it logs a portion for");
        const takes = html.indexOf('<h3 class="fd-sheet__label">Takes</h3>');
        const logged = html.indexOf(
            '<h3 class="fd-sheet__label">Already logged at Dinner for</h3>',
        );
        expect(takes).toBeGreaterThan(0);
        expect(logged).toBeGreaterThan(takes);
        const chips = [
            ...html.matchAll(
                /<li><span class="fd-pill-chip( fd-pill-chip--on)?" data-value="([^"]+)"><span class="fd-pill-chip__label">([^<]*)<\/span>/g,
            ),
        ].map((m) => [m[2], m[3], m[1] !== undefined]);
        expect(chips).toEqual([
            ["u-ethan", "Ethan", true],
            ["u-mia", "Mia", true],
            ["u-sam", "Sam", false],
        ]);
    });

    test("the logged-meal sheet's subtitle names the meal, its day, who and that it only takes stock", () => {
        const logged = (over: Partial<CookSheetView>) =>
            renderCookSheet(
                view({
                    ateIt: false,
                    today: "2026-12-12",
                    loggedSlot: "dinner",
                    mealDate: "2026-12-12",
                    people: PEOPLE.map((p) => ({
                        ...p,
                        checked: p.memberId !== "u-sam",
                    })),
                    ...over,
                }),
            );
        const subtitle = (html: string) =>
            /<p class="fd-sheet__subtitle"[^>]*>([^<]*)<\/p>/.exec(html)?.[1];
        expect(subtitle(logged({}))).toBe(
            "Dinner today · Ethan, Mia · only takes stock",
        );
        expect(subtitle(logged({ mealDate: "2026-12-11" }))).toBe(
            "Dinner yesterday · Ethan, Mia · only takes stock",
        );
        expect(subtitle(logged({ mealDate: "2026-12-10" }))).toBe(
            "Dinner Thu 10 Dec · Ethan, Mia · only takes stock",
        );
        // Nobody read as logged: the rest of the line stands.
        expect(
            subtitle(
                logged({
                    people: PEOPLE.map((p) => ({ ...p, checked: false })),
                }),
            ),
        ).toBe("Dinner today · only takes stock");
        // A sheet that logs has no subtitle.
        expect(subtitle(renderCookSheet(view()))).toBeUndefined();
    });

    test("focus parks on the panel, not on the stepper's number", () => {
        expect(renderCookSheet(view())).toContain(
            `id="${COOK_SHEET_ID}" data-fd-sheet-focus="panel"`,
        );
    });

    test("opens on load with its error after a failed confirm", () => {
        const html = renderCookSheet(
            view({ open: true, error: "Unknown food." }),
        );
        expect(html).toContain("data-sheet-open-on-load");
        expect(html).toContain("Unknown food.");
        expect(html).toContain('role="alert"');
    });

    test("a preview that could not be built says so and still lets you cook", () => {
        const html = renderCookSheet(
            view({ preview: null, previewError: "Unknown food." }),
        );
        expect(html).toContain("Unknown food.");
        expect(html).toContain(">Cooked it</span>");
    });
});

function logView(over: Partial<RecipeLogSheetView> = {}): RecipeLogSheetView {
    return {
        recipeId: "r1",
        recipeName: "Salmon, rice & spinach",
        today: "2026-12-12",
        date: "2026-12-12",
        through: "",
        slot: "dinner",
        people: PEOPLE.map((p) => ({ ...p, checked: true })),
        submitKey: "key-9",
        ...over,
    };
}

/** The row of the Log sheet whose title is `title`, as its markup. */
function logRow(html: string, title: string): string {
    const at = html.indexOf(
        `<span class="fd-item-row__title" title="${title}">`,
    );
    const from = html.lastIndexOf("<li", at);
    return html.slice(from, html.indexOf("</li>", at));
}

describe("renderRecipeLogSheet", () => {
    test("is a dialog posting to the recipe's log with Day, Through, Meal and People", () => {
        const html = renderRecipeLogSheet(logView());
        expect(html).toContain(`id="${RECIPE_LOG_SHEET_ID}"`);
        expect(html).toContain('action="/recipes/r1/log"');
        expect(html).toContain("Log Salmon, rice &amp; spinach");
        expect(html).toContain('name="meal_type" value="dinner"');
        expect(html).toContain('<h3 class="fd-sheet__label">People</h3>');
        expect(html).toContain('name="submit_key" value="key-9"');
    });

    test("Day, Through and Meal are rows that read the frame's words", () => {
        const html = renderRecipeLogSheet(
            logView({ today: "2026-12-12", date: "2026-12-13" }),
        );
        const day = logRow(html, "Day");
        expect(day).toContain(
            '<span class="fd-item-row__value">Tomorrow</span>',
        );
        expect(day).toMatch(
            /<input class="fd-recipe-log__date" type="date" name="date" value="2026-12-13" aria-label="Day"[^>]*data-fd-log-day>/,
        );
        const through = logRow(html, "Through");
        expect(through).toContain(
            '<span class="fd-item-row__value">Just that day</span>',
        );
        expect(through).toMatch(
            /<input class="fd-recipe-log__date" type="date" name="through" value="" aria-label="Through"[^>]*data-fd-log-through>/,
        );
        expect(logRow(html, "Meal")).toContain(
            '<span class="fd-item-row__value">Dinner</span>',
        );
        // The hint the old Through field carried is the row's own words now.
        expect(html).not.toContain("Blank is just that day.");
    });

    test("a Through day is named as the plan sheet names a day", () => {
        const html = renderRecipeLogSheet(
            logView({ date: "2026-12-12", through: "2026-12-15" }),
        );
        expect(logRow(html, "Day")).toContain(">Today</span>");
        expect(logRow(html, "Through")).toContain(">Tue 15 Dec</span>");
        expect(logRow(html, "Through")).toContain(
            'name="through" value="2026-12-15"',
        );
    });

    test("the form carries the household's today for the script's labels", () => {
        expect(renderRecipeLogSheet(logView())).toContain(
            'data-fd-log-form data-today="2026-12-12"',
        );
    });

    test("a ticked person has a ring and a portions stepper; an unticked one says Not having it", () => {
        const html = renderRecipeLogSheet(
            logView({
                people: PEOPLE.map((p) => ({
                    ...p,
                    checked: p.memberId !== "u-sam",
                })),
            }),
        );
        const mia = logRow(html, "Mia");
        expect(mia).toMatch(/name="person" value="u-mia" checked/);
        expect(mia).toContain('name="portions_u-mia"');
        expect(mia).toContain('value="1.5"');
        const sam = logRow(html, "Sam");
        expect(sam).not.toMatch(/name="person" value="u-sam"[^>]*checked/);
        expect(sam).toContain(
            '<span class="fd-item-row__value">Not having it</span>',
        );
        // The portions still post, so ticking the row with no script logs what was saved.
        expect(sam).toContain('name="portions_u-sam"');
    });

    test("the Meal row ends in the frame's chevron (Dinner ›), inside its pull-down trigger", () => {
        const meal = logRow(renderRecipeLogSheet(logView()), "Meal");
        expect(meal).toMatch(
            /<button[^>]*data-fd-menu-trigger[^>]*>[\s\S]*?<span class="fd-item-row__value">Dinner<\/span><span class="fd-item-row__trail fd-item-row__chevron" aria-hidden="true">[\s\S]*?<\/span><\/button>/,
        );
        // Day and Through keep theirs; the menu's own panel gets none.
        expect(meal.match(/fd-item-row__chevron/g)).toHaveLength(1);
    });

    test("a person's portions read as the frame has them: whole, halves and quarters as fractions (1½ portions)", () => {
        const shown = (portions: number) => {
            const html = renderRecipeLogSheet(
                logView({
                    people: [
                        {
                            memberId: "u-mia",
                            name: "Mia",
                            portions,
                            checked: true,
                        },
                    ],
                }),
            );
            const label =
                /<span class="fd-recipe-person__shown" aria-hidden="true" data-fd-portions-shown>([^<]*)<\/span>/.exec(
                    logRow(html, "Mia"),
                );
            return label?.[1];
        };
        expect(
            [0.5, 1, 1.5, 2, 2.25, 2.75, 3, 1.1].map((n) => [n, shown(n)]),
        ).toEqual([
            [0.5, "½"],
            [1, "1"],
            [1.5, "1½"],
            [2, "2"],
            [2.25, "2¼"],
            [2.75, "2¾"],
            [3, "3"],
            [1.1, "1.1"],
        ]);
        // The number input stays the field (it posts, and takes a typed value).
        const html = renderRecipeLogSheet(
            logView({
                people: [
                    {
                        memberId: "u-mia",
                        name: "Mia",
                        portions: 1.5,
                        checked: true,
                    },
                ],
            }),
        );
        const mia = logRow(html, "Mia");
        expect(mia).toContain('name="portions_u-mia"');
        expect(mia).toContain('id="fd-recipe-log-portions-u-mia"');
        expect(mia).toContain(">portions</span>");
    });

    test("a person's row is the one the stylesheet's green dot names, and the form starts with the script off", () => {
        const html = renderRecipeLogSheet(logView());
        expect(logRow(html, "Ethan")).toContain(
            'class="fd-item-row fd-recipe-person',
        );
        // Only `client/v2/recipes.js` sets this, once it runs: no script, no fractions.
        expect(html).not.toContain("data-fd-log-ready");
    });

    test("the button counts who is ticked", () => {
        const button = (html: string) =>
            /<button[^>]*data-fd-log-submit[^>]*>[\s\S]*?<\/button>/.exec(
                html,
            )![0];
        const all = button(renderRecipeLogSheet(logView()));
        expect(all).toContain('form="fd-recipe-log-form"');
        expect(all).toContain(">Log for 3</span>");
        const two = renderRecipeLogSheet(
            logView({
                people: PEOPLE.map((p) => ({
                    ...p,
                    checked: p.memberId !== "u-sam",
                })),
            }),
        );
        expect(button(two)).toContain(">Log for 2</span>");
        // Nobody ticked: the script turns the button off (the api refuses it in words otherwise).
        const none = renderRecipeLogSheet(
            logView({ people: PEOPLE.map((p) => ({ ...p, checked: false })) }),
        );
        expect(button(none)).toContain(">Log for 0</span>");
    });

    test("opens on load with its error after a refused log", () => {
        const html = renderRecipeLogSheet(
            logView({ open: true, error: "Pick a day." }),
        );
        expect(html).toContain("data-sheet-open-on-load");
        expect(html).toContain("Pick a day.");
        expect(html).toContain('role="alert"');
    });

    test("escapes the recipe's name", () => {
        const html = renderRecipeLogSheet(
            logView({ recipeName: "<b>Bad</b>" }),
        );
        expect(html).not.toContain("<b>Bad</b>");
        expect(html).toContain("&lt;b&gt;Bad&lt;/b&gt;");
    });
});

describe("cookPreviewChanges", () => {
    test("is empty when the stock is what the preview showed", () => {
        const p = preview();
        const expected = parseExpectedCook(serializeExpectedCook(p));
        expect(cookPreviewChanges(expected, p)).toEqual([]);
    });

    test("names an item whose amounts moved", () => {
        const expected = parseExpectedCook(serializeExpectedCook(preview()));
        const now = preview({
            lines: preview().lines.map((line) =>
                line.fromItemId === "i-rice"
                    ? { ...line, before: 1.5, after: 1.1 }
                    : line,
            ),
        });
        expect(cookPreviewChanges(expected, now)).toEqual(["Jasmine rice"]);
    });

    test("names an item that appeared, vanished or became short", () => {
        const expected = parseExpectedCook(serializeExpectedCook(preview()));
        const now = preview({
            lines: preview().lines.filter((l) => l.fromItemId !== "i-lemon"),
            shortfalls: [
                {
                    foodId: "f-lemon",
                    displayName: "Lemon",
                    amount: 1,
                    unit: "each",
                    unknownFactor: false,
                },
            ],
        });
        expect(cookPreviewChanges(expected, now).sort()).toEqual(["Lemon"]);
    });

    test("ignores sub-tenth rounding noise", () => {
        const expected = parseExpectedCook(serializeExpectedCook(preview()));
        const now = preview({
            lines: preview().lines.map((line) => ({
                ...line,
                after: line.after + 0.01,
            })),
        });
        expect(cookPreviewChanges(expected, now)).toEqual([]);
    });

    test("a preview for other servings than are cooked is not compared", () => {
        const expected = parseExpectedCook(
            serializeExpectedCook(preview({ totalPortions: 2 })),
        );
        const now = preview({
            totalPortions: 4,
            lines: preview().lines.map((l) => ({ ...l, after: 0 })),
        });
        expect(cookPreviewChanges(expected, now)).toEqual([]);
    });

    test("no expected state means nothing to compare", () => {
        expect(cookPreviewChanges(null, preview())).toEqual([]);
        expect(parseExpectedCook("not json")).toBeNull();
        expect(parseExpectedCook('{"v":2,"l":"x","s":[]}')).toBeNull();
        expect(parseExpectedCook('{"l":[],"s":[]}')).toBeNull();
        expect(parseExpectedCook("")).toBeNull();
    });
});
