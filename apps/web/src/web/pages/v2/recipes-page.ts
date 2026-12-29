import { shortDayLabel } from "../../../view/lib/day-label.js";
import {
    encodeGroceryPick,
    type GroceryOutcome,
} from "../../../view/recipes.js";
import type { FridgeItem, FridgeLocation } from "../../../view/lib/fridge.js";
import { formatFridgeExpiryLabel } from "./kitchen-fridge.js";
import {
    recipeSteps,
    recipeTimeLabel,
    type Recipe,
    type RecipeGap,
    type RecipeIngredient,
    type RecipeMacros,
} from "../../../view/lib/recipes.js";
import {
    fridgeItemMatchesFood,
    type FamilyFoodRow,
} from "../../../view/lib/stock.js";
import {
    formatLogMacroGrams,
    formatLogMacroKcal,
} from "../../../view/lib/log-macro-format.js";
import type { AppChromeBase } from "../../attention.js";
import { formatRecipeAmountParts } from "./amount-text.js";
import { button } from "../../components/v2/button.js";
import { detailBar } from "../../components/v2/detail-bar.js";
import { icon } from "../../components/v2/icon.js";
import { esc, join, raw, type Html } from "../../components/v2/html.js";
import { itemRow } from "../../components/v2/item-row.js";
import { listGroup } from "../../components/v2/list-group.js";
import { menu, type MenuItem } from "../../components/v2/menu.js";
import { pageHeader } from "../../components/v2/page-header.js";
import { pageLayout } from "../../components/v2/page-layout.js";
import { sectionHeader } from "../../components/v2/section-header.js";
import { sheet, sheetSection } from "../../components/v2/sheet.js";
import { statTiles, type StatTile } from "../../components/v2/stat-tiles.js";
import { APP_PATHS } from "../../route-map.js";
import { renderAppShell } from "../../shell.js";
import {
    renderMentionCards,
    stepWithMentions,
    type MentionWarningView,
} from "./recipes-page-mentions.js";
import {
    COOK_SHEET_ID,
    RECIPE_LOG_SHEET_ID,
    renderCookSheet,
    renderRecipeLogSheet,
    type CookSheetView,
    type RecipeLogSheetView,
} from "./recipes-page-cook.js";
import {
    addIngredientHref,
    editableIngredientRow,
    ingredientWarnings,
    INGREDIENT_ADD_SHEET_ID,
    importLinesOf,
    renderIngredientSheets,
    unreadableLines,
    warningButton,
    type IngredientEditView,
    type RecipeIngredientEditState,
    type RecipeLineProblem,
} from "./recipes-page-ingredients.js";
import { RECIPE_SHARE_SHEET_ID, renderShareSheet } from "./share-sheet.js";

/** One ingredient row of the Add to groceries sheet, as the api sent it. */
export type RecipeGroceryRow = {
    foodId: string;
    name: string;
    /** Null together with `unit`: a row with no amount ("to taste"). */
    amount: number | null;
    unit: string | null;
    state: "missing" | "on_list" | "enough" | "some" | "none";
    /** Whether the row starts ticked. */
    ticked: boolean;
    listed: { amount: number; unit: string }[];
    have: { amount: number; unit: string }[];
};

export type RecipeLoggedView = {
    /** The first day logged, and the last (the same for one day). */
    from: string;
    to: string;
    /** The log's key, which the add sends back with the days. */
    logKey: string;
    /** This recipe's missing foods, as the api counted them. */
    missingCount: number;
    /** The days are all before today: no count is shown. */
    past: boolean;
    /** The sheet's rows. None: no button (an older api, or nothing to add). */
    rows: RecipeGroceryRow[];
    /** Whether the viewer may put things on the grocery list. */
    canAdd: boolean;
    /** Made when the page is drawn: the api takes one key once. */
    submitKey: string;
    /** What the sheet's add just did, on the page it comes back to. */
    outcome?: GroceryOutcome;
    /** The sheet opens on load (a refused add). */
    open?: boolean;
    error?: string;
};

export const RECIPE_NOT_IN_STOCK_ID = "__not_in_stock__";

/** The "Discard this recipe?" sheet the importer's landing opens before a link or form leaves it. */
export const RECIPE_LEAVE_SHEET_ID = "fd-recipe-leave-sheet";
const RECIPE_LEAVE_FORM_ID = "fd-recipe-leave-form";

/**
 * What the sheet says besides its question. Discard deletes the draft now; a
 * draft left unsaved goes on its expiry day, the one the draft card names
 * (the browser's back button and a closed tab are not held, so the words hold
 * for every way off the page).
 */
export function leaveMessage(expiresOn: string | null): string {
    const day = draftDayLabel(expiresOn);
    return day
        ? `Discard deletes it now. A draft you leave unsaved is deleted on ${day}.`
        : "Discard deletes it now. A draft you leave unsaved is deleted when it expires.";
}

/** An expiry day as the draft card names it. */
function draftDayLabel(expiresOn: string | null): string | null {
    if (!expiresOn) return null;
    return shortDayLabel(expiresOn);
}

/**
 * The leave guard of a draft's first landing after an import: Keep editing
 * stays on the page, Discard posts the discard route (which deletes the draft,
 * and answers where it always does). `client/v2/recipes.js` opens it when a
 * link, a Turbo visit or a form would leave the page.
 */
function leaveSheet(recipeId: string, expiresOn: string | null): string {
    return sheet({
        id: RECIPE_LEAVE_SHEET_ID,
        placement: "dialog",
        header: { kind: "title", title: "Discard this recipe?" },
        body: join([
            raw(
                `<form id="${RECIPE_LEAVE_FORM_ID}" method="post" action="/recipes/${esc(recipeId)}/discard"></form>`,
            ),
            sheetSection({
                kind: "message",
                text: leaveMessage(expiresOn),
            }),
        ]),
        actions: {
            kind: "destructive",
            cancel: {
                label: "Keep editing",
                attrs: { command: "close", commandfor: RECIPE_LEAVE_SHEET_ID },
            },
            danger: {
                label: "Discard",
                type: "submit",
                form: RECIPE_LEAVE_FORM_ID,
            },
        },
        focus: "panel",
    });
}

export type RecipeIngredientPlaceLine = {
    ingredientId: string;
    displayName: string;
    amountLabel: string;
    expiresOn: string | null;
};

export type RecipeIngredientPlaceGroup = {
    placeId: string;
    placeName: string;
    lines: RecipeIngredientPlaceLine[];
};

/**
 * Whose version of the recipe the page shows, and who may be picked instead.
 * Absent on a recipe nobody has a version of (a household of one with no
 * changes) and on a draft: the caption is then a plain "Per serving".
 */
export type RecipeVersionPicker = {
    /** The viewer's own id: their version is the page's address with no `member`. */
    viewerId: string;
    /** `base`, or the id of the member whose version is shown. */
    viewing: string;
    /** Who the caption names: "Base" or the person's name. */
    viewingName: string;
    /** How many changes the shown version has from the base; 0 for the base. */
    changeCount: number;
    /** Every member of the household, in the order the menu lists them. */
    people: { userId: string; name: string }[];
    /** The viewer may open the compare page (`household.align_recipe_versions`). */
    canCompare: boolean;
};

export type RecipeDetailV2View = {
    chrome: AppChromeBase;
    recipe: Recipe;
    ingredients: IngredientRow[];
    ingredientGroups: RecipeIngredientPlaceGroup[];
    macrosPerPortion: RecipeMacros;
    /**
     * What the macros lack, one per reason and ingredient (from the recipe's
     * notices). Each draws a warning icon on its ingredient's row, which opens
     * the sentence and a link to the food.
     */
    gaps?: readonly RecipeGap[];
    /**
     * The viewer may change the recipe's lines: they have `recipe.edit` and
     * the lines shown are the base's own (not a version with changes). Rows
     * then open an edit sheet, and Add ingredient shows.
     */
    editable?: boolean;
    /** An ingredient sheet that is open on load, with its refusal and what was typed. */
    edit?: RecipeIngredientEditState;
    /**
     * The member view the address names (`base`, or another member's id): the
     * ingredient links and forms carry it, so an edit lands where it started.
     */
    member?: string;
    /** The foods on the Usuals list, so a warning's food link opens the right sheet. */
    usualFoodIds?: readonly string[];
    /** How many portions of the recipe are the viewer's own; absent shows no line. */
    portionCount?: number;
    /** The whose-version pull-down; see {@link RecipeVersionPicker}. */
    versions?: RecipeVersionPicker;
    /** The viewer has starred this recipe. Absent means not. */
    favourite?: boolean;
    /**
     * Foods the steps use that the ingredients lack, each with Add and Dismiss.
     * Advice only; absent or empty shows nothing.
     */
    mentions?: MentionWarningView[];
    /** The cook sheet. Absent when the recipe cannot be cooked (a draft). */
    cook?: CookSheetView;
    /** Ingredient food ids an unticked grocery line already covers. */
    onList?: readonly string[];
    /** The Log sheet: the recipe on a day or a range of days, for people. */
    log?: RecipeLogSheetView;
    /**
     * What a Log just wrote: the days, and how many foods those meals still lack
     * (the ones this recipe needs) with the Add to groceries that puts them on the
     * list. Absent when the page was not reached by a Log.
     */
    logged?: RecipeLoggedView;
    /**
     * The Share sheet; a refused post re-renders the page with it open. Absent
     * leaves the Share item and the sheet out (`mcp-share-links` is off).
     */
    share?: { open?: boolean; error?: string };
    /**
     * Set when the recipe is an imported draft nobody has saved: what the
     * check still finds and when the sweep deletes it. The page then shows the
     * draft bar, with Save, in place of Log and Cook.
     */
    draft?: {
        /**
         * What the check still finds. One about an ingredient is that row's
         * warning icon; one about an unreadable line is that line's row in the
         * card (`lines`); the rest are listed in the card.
         */
        problems: RecipeLineProblem[];
        expiresOn: string | null;
        /** The viewer may save recipes (`recipe.edit`). */
        canSave: boolean;
        /** The viewer imported it, or is the owner. */
        canDiscard: boolean;
        /**
         * The page is the importer's first landing after the app import
         * (`?imported=1`, and the draft is theirs): it asks "Discard this
         * recipe?" before anything leaves it. Never on a later visit or on
         * another person's draft.
         */
        leaveGuard: boolean;
    };
    error?: string;
};

type IngredientRow = Pick<
    RecipeIngredient,
    "id" | "foodId" | "displayName" | "quantity" | "note"
> & {
    /** The food's own name (the title can carry its usual product too). */
    foodName?: string;
    /** The food's own unit, for the edit sheet of a line with no amount. */
    defaultUnit?: string;
    /**
     * How the shown version's line differs from the base, said as the row's
     * first subline words ("Yours · base 6 oz"); absent on a line the base
     * has as it is.
     */
    versionNote?: string;
};

function ingredientAmountLabel(
    quantity: RecipeIngredient["quantity"],
    note: string | null,
): string {
    if (quantity == null) return note?.trim() || "to taste";
    return formatRecipeAmountParts(quantity.amount, quantity.unit);
}

function soonestExpiry(dates: Array<string | null | undefined>): string | null {
    const set = dates.filter((d): d is string => Boolean(d?.trim()));
    if (set.length === 0) return null;
    return set.slice().sort()[0]!;
}

export function groupRecipeIngredientsByPlace(
    ingredients: IngredientRow[],
    fridgeItems: FridgeItem[],
    locations: FridgeLocation[],
    familyFoodMap: ReadonlyMap<string, FamilyFoodRow>,
): RecipeIngredientPlaceGroup[] {
    const sortedLocations = locations
        .slice()
        .sort(
            (a, b) => a.sortOrder - b.sortOrder || a.name.localeCompare(b.name),
        );
    const groupMap = new Map<string, RecipeIngredientPlaceGroup>();
    for (const loc of sortedLocations) {
        groupMap.set(loc.id, {
            placeId: loc.id,
            placeName: loc.name,
            lines: [],
        });
    }
    const notInStock: RecipeIngredientPlaceLine[] = [];

    for (const ingredient of ingredients) {
        const needFoodId = ingredient.foodId;
        const matches =
            needFoodId == null
                ? []
                : fridgeItems.filter((item) =>
                      fridgeItemMatchesFood(
                          item.foodId,
                          needFoodId,
                          familyFoodMap,
                      ),
                  );
        const amountLabel = ingredientAmountLabel(
            ingredient.quantity,
            ingredient.note,
        );
        if (matches.length === 0) {
            notInStock.push({
                ingredientId: ingredient.id,
                displayName: ingredient.displayName,
                amountLabel,
                expiresOn: null,
            });
            continue;
        }
        const placed = new Set<string>();
        for (const loc of sortedLocations) {
            const inLoc = matches.filter((item) => item.locationId === loc.id);
            if (inLoc.length === 0) continue;
            placed.add(loc.id);
            const group = groupMap.get(loc.id)!;
            group.lines.push({
                ingredientId: ingredient.id,
                displayName: ingredient.displayName,
                amountLabel,
                expiresOn: soonestExpiry(inLoc.map((item) => item.expiresOn)),
            });
        }
        const unlocated = matches.filter(
            (item) =>
                !sortedLocations.some((loc) => loc.id === item.locationId),
        );
        if (unlocated.length > 0 && placed.size === 0) {
            notInStock.push({
                ingredientId: ingredient.id,
                displayName: ingredient.displayName,
                amountLabel,
                expiresOn: soonestExpiry(
                    unlocated.map((item) => item.expiresOn),
                ),
            });
        }
    }

    const out: RecipeIngredientPlaceGroup[] = [];
    for (const loc of sortedLocations) {
        const group = groupMap.get(loc.id)!;
        if (group.lines.length > 0) out.push(group);
    }
    if (notInStock.length > 0) {
        out.push({
            placeId: RECIPE_NOT_IN_STOCK_ID,
            placeName: "Not in stock",
            lines: notInStock,
        });
    }
    return out;
}

function macroValue(value: number | null | undefined, grams: boolean) {
    if (value == null) return "—";
    return grams ? formatLogMacroGrams(value) : formatLogMacroKcal(value);
}

/**
 * "Per serving" and the four tiles; a figure the recipe cannot give is a dash,
 * never a zero. What the totals lack is a warning icon on each ingredient's
 * row, not a list here.
 */
function macrosBlock(
    macros: RecipeMacros,
    portionCount: number | undefined,
    caption: string,
    portionsFor: string,
): string {
    const tiles: StatTile[] = [
        {
            label: "kcal",
            value: macroValue(macros.calories, false),
            dot: "calories",
        },
        {
            label: "Protein",
            value: macroValue(macros.protein_g, true),
            ...(macros.protein_g != null ? { unit: "g" } : {}),
            dot: "protein",
        },
        {
            label: "Carbs",
            value: macroValue(macros.carbs_g, true),
            ...(macros.carbs_g != null ? { unit: "g" } : {}),
            dot: "carbs",
        },
        {
            label: "Fat",
            value: macroValue(macros.fat_g, true),
            ...(macros.fat_g != null ? { unit: "g" } : {}),
            dot: "fat",
        },
    ];
    const portions =
        portionCount == null
            ? ""
            : `<p class="fd-recipe-caption fd-recipe-portions">${esc(portionCount === 1 ? `1 portion for ${portionsFor}` : `${portionCount} portions for ${portionsFor}`)}</p>`;
    return `<section class="fd-recipe-macros" aria-label="Per serving">${caption}${String(
        statTiles(tiles, {
            label: "Per serving",
            className: "fd-recipe-macro-tiles",
        }),
    )}${portions}</section>`;
}

type IngredientPlace = {
    amountLabel: string;
    inStock: boolean;
    places: string[];
    expiresOn: string | null;
};

/** What each ingredient's row says about the kitchen, by ingredient id. */
function placesByIngredient(
    groups: readonly RecipeIngredientPlaceGroup[],
): Map<string, IngredientPlace> {
    const out = new Map<string, IngredientPlace>();
    for (const group of groups) {
        const inStock = group.placeId !== RECIPE_NOT_IN_STOCK_ID;
        for (const line of group.lines) {
            const known = out.get(line.ingredientId);
            if (!known) {
                out.set(line.ingredientId, {
                    amountLabel: line.amountLabel,
                    inStock,
                    places: inStock ? [group.placeName] : [],
                    expiresOn: line.expiresOn,
                });
                continue;
            }
            if (inStock) {
                known.inStock = true;
                if (!known.places.includes(group.placeName)) {
                    known.places.push(group.placeName);
                }
            }
            known.expiresOn = soonestExpiry([known.expiresOn, line.expiresOn]);
        }
    }
    return out;
}

export const VERSION_MENU_LABEL = "Whose version";

/**
 * What a changed line of a version says about the base, as the row's first
 * subline words: who changed it and what it was ("Yours · base 6 oz"). `who`
 * is "Yours" or "Mia's".
 */
export function ingredientVersionNote(
    who: string,
    change: "amount" | "food" | "add",
    base: Pick<RecipeIngredient, "displayName" | "quantity"> | undefined,
): string {
    if (change === "add" || !base) return `${who} · not in base`;
    const amount = base.quantity
        ? formatRecipeAmountParts(base.quantity.amount, base.quantity.unit)
        : "to taste";
    return change === "food"
        ? `${who} · base ${base.displayName} ${amount}`
        : `${who} · base ${amount}`;
}

function changesLabel(count: number): string {
    return `${count} ${count === 1 ? "change" : "changes"} from base`;
}

/**
 * The caption over the macro tiles. With a version to pick it is the Link
 * button of the whose-version pull-down ("Per serving · Ethan · 1 change from
 * base"): Base, each member, and Compare versions for an admin or the owner.
 * Without one it is the plain words.
 */
function perServingCaption(view: RecipeDetailV2View): string {
    const picker = view.versions;
    if (!picker) return `<p class="fd-recipe-caption">Per serving</p>`;
    const recipeId = view.recipe.id;
    const items: MenuItem[] = [
        {
            kind: "checked",
            label: "Base",
            checked: picker.viewing === "base",
            href: `/recipes/${recipeId}?member=base`,
        },
        // The viewer comes right after Base, then everyone else.
        ...[...picker.people]
            .sort(
                (a, b) =>
                    Number(b.userId === picker.viewerId) -
                    Number(a.userId === picker.viewerId),
            )
            .map((person): MenuItem => ({
                kind: "checked",
                label: person.name,
                checked: picker.viewing === person.userId,
                href:
                    person.userId === picker.viewerId
                        ? `/recipes/${recipeId}`
                        : `/recipes/${recipeId}?member=${encodeURIComponent(person.userId)}`,
            })),
    ];
    if (picker.canCompare) {
        items.push({
            kind: "link",
            label: "Compare versions",
            href: `/recipes/${recipeId}/compare`,
        });
    }
    const label = [
        "Per serving",
        picker.viewingName,
        ...(picker.changeCount > 0 ? [changesLabel(picker.changeCount)] : []),
    ].join(" · ");
    return String(
        menu({
            label: VERSION_MENU_LABEL,
            anchor: "link",
            link: { label, icon: "users" },
            className: "fd-recipe-version",
            items,
        }),
    );
}

function ingredientSubline(
    place: IngredientPlace | undefined,
    onList: boolean,
    versionNote?: string,
): string {
    const stock =
        !place || !place.inStock
            ? "Not in stock"
            : place.expiresOn
              ? `${place.places.join(", ")} · expires ${formatFridgeExpiryLabel(place.expiresOn)}`
              : place.places.join(", ");
    const line = onList ? `${stock} · On the list` : stock;
    return versionNote ? `${versionNote} · ${line}` : line;
}

/**
 * An ingredient's ⋯: Open food, and Add to grocery list on a saved recipe
 * (a draft cannot be put on the list, and a food already on it says so). The add posts to this recipe's own
 * route, which adds the food with its usual amount and store and comes back
 * to the recipe.
 */
function ingredientMenu(
    recipeId: string,
    ingredient: Pick<RecipeIngredient, "foodId" | "displayName">,
    draft: boolean,
    onList: boolean,
): Html {
    const items: MenuItem[] = [];
    if (ingredient.foodId) {
        items.push({
            kind: "link",
            label: "Open food",
            href: `${APP_PATHS.product}/${ingredient.foodId}?from=${encodeURIComponent(`/recipes/${recipeId}`)}`,
        });
    }
    if (ingredient.foodId && !draft && !onList) {
        items.push({
            kind: "post",
            label: "Add to grocery list",
            action: `/recipes/${recipeId}/ingredients/${ingredient.foodId}/add-to-grocery`,
        });
    }
    return menu({
        label: `Actions for ${ingredient.displayName}`,
        anchor: "more",
        items,
    });
}

/** The words of the page's ingredient editing, as the sheets and rows read them. */
function ingredientEditView(view: RecipeDetailV2View): IngredientEditView {
    return {
        recipeId: view.recipe.id,
        member: view.member,
        usualFoodIds: view.usualFoodIds,
        editable: view.editable === true,
        draft: Boolean(view.draft),
        edit: view.edit,
        gaps: view.gaps,
        problems: view.draft?.problems,
    };
}

function ingredientsSection(view: RecipeDetailV2View): string {
    const places = placesByIngredient(view.ingredientGroups);
    const listed = new Set(view.onList ?? []);
    const editing = ingredientEditView(view);
    const warnings = ingredientWarnings(editing);
    const header = sectionHeader({
        label: "Ingredients",
        count: view.ingredients.length,
        rule: false,
        id: "fd-recipe-ingredients-heading",
        ...(view.editable
            ? {
                  action: {
                      label: "Add ingredient",
                      href: addIngredientHref(view.recipe.id, view.member),
                      // Opens its sheet at once (`kitchen.js`); the link works with no script.
                      data: { "fd-open-item": INGREDIENT_ADD_SHEET_ID },
                  },
              }
            : {}),
    });
    if (view.ingredients.length === 0) {
        return `<div class="fd-recipe-group">${String(header)}<p class="fd-recipe-empty">No ingredients yet.</p></div>`;
    }
    const rows = view.ingredients.map((ingredient) => {
        const place = places.get(ingredient.id);
        const onList =
            ingredient.foodId != null && listed.has(ingredient.foodId);
        const words = {
            meta:
                place?.amountLabel ??
                ingredientAmountLabel(ingredient.quantity, ingredient.note),
            subtitle: ingredientSubline(place, onList, ingredient.versionNote),
        };
        const problems = warnings.get(ingredient.id) ?? [];
        if (view.editable) {
            return editableIngredientRow(editing, ingredient, words, problems);
        }
        const menuHtml = ingredientMenu(
            view.recipe.id,
            ingredient,
            Boolean(view.draft),
            onList,
        );
        return itemRow({
            title: ingredient.displayName,
            meta: words.meta,
            subtitle: words.subtitle,
            trailing: {
                kind: "control",
                html:
                    problems.length > 0
                        ? raw(
                              `<span class="fd-recipe-row-actions">${warningButton(ingredient.id, ingredient.displayName)}${menuHtml}</span>`,
                          )
                        : menuHtml,
            },
        });
    });
    return `<div class="fd-recipe-group">${String(header)}${String(
        listGroup({ rows, label: "Ingredients" }),
    )}</div>`;
}

function instructionsHtml(
    instructions: string | null,
    mentions: readonly MentionWarningView[] | undefined,
): string {
    const steps = recipeSteps(instructions);
    const head = String(
        sectionHeader({
            label: "Steps",
            rule: false,
            id: "fd-recipe-method-heading",
        }),
    );
    if (steps.length === 0) {
        return `<div class="fd-recipe-group">${head}<p class="fd-recipe-empty">No steps yet.</p></div>`;
    }
    return `<div class="fd-recipe-group">${head}<ol class="fd-recipe-steps">${steps.map((step, i) => `<li>${stepWithMentions(step, i, mentions)}</li>`).join("")}</ol></div>`;
}

function recipeSourceHint(sourceUrl: string | null): string {
    if (!sourceUrl?.trim()) return "";
    try {
        const host = new URL(sourceUrl).hostname.replace(/^www\./, "");
        return host ? `from ${host}` : "";
    } catch {
        return "";
    }
}

export const RECIPE_GROCERY_SHEET_ID = "fd-recipe-grocery-sheet";
const RECIPE_GROCERY_FORM_ID = "fd-recipe-grocery-form";

function loggedDays(logged: RecipeLoggedView): string {
    return logged.from === logged.to
        ? shortDayLabel(logged.from)
        : `${shortDayLabel(logged.from)} to ${shortDayLabel(logged.to)}`;
}

/**
 * "Logged · Sat 12 Dec", then "3 missing · Add to groceries": what a Log just
 * wrote, and the button that opens the sheet of its ingredients. A past day
 * shows the button alone; with no rows from the api (an older api) or no right
 * to edit there is no button. Right after an add, "Added" stands where "Nothing
 * missing" does, or the food that wasn't added.
 */
function loggedLine(logged: RecipeDetailV2View["logged"]): string {
    if (!logged) return "";
    const { outcome } = logged;
    const added = outcome?.notAdded === 0;
    const parts: string[] = [];
    if (added) {
        parts.push(
            `<span class="fd-recipe-logged__added">${String(icon("check"))}Added</span>`,
        );
    } else if (outcome) {
        const what =
            outcome.notAdded === 1
                ? `<span class="fd-recipe-logged__food">${esc(outcome.name)}</span>`
                : `${outcome.notAdded} foods`;
        parts.push(
            `<span class="fd-recipe-logged__left">${String(icon("warning"))}${what} not added</span>`,
        );
    }
    if (!logged.past && (!outcome || (added && logged.missingCount > 0))) {
        parts.push(
            `<span class="fd-recipe-logged__count">${logged.missingCount > 0 ? `${logged.missingCount} missing` : "Nothing missing"}</span>`,
        );
    }
    const count = parts.map((part) => `${part} · `).join("");
    const add =
        logged.canAdd && logged.rows.length > 0
            ? `<div class="fd-recipe-logged__add">${count}${String(button({ variant: "link", size: "md", icon: "cart", label: "Add to groceries", attrs: { command: "show-modal", commandfor: RECIPE_GROCERY_SHEET_ID } }))}</div>`
            : "";
    return `<div class="fd-recipe-caption fd-recipe-logged" role="status"><p>Logged · ${esc(loggedDays(logged))}</p>${add}</div>`;
}

/** What a row says under its name. */
function groceryRowState(row: RecipeGroceryRow): string {
    const say = (list: RecipeGroceryRow["listed"]) =>
        list.map((e) => formatRecipeAmountParts(e.amount, e.unit)).join(", ");
    const onList =
        row.listed.length > 0 ? `On the list: ${say(row.listed)}` : "";
    const have = row.have.length > 0 ? `You have ${say(row.have)}` : "";
    switch (row.state) {
        case "missing":
            return ["Missing", onList, have].filter(Boolean).join(" · ");
        case "on_list":
            return onList || "On the list";
        case "enough":
            return "You have enough";
        case "some":
            return have || "You have some";
        case "none":
            return "None left";
    }
}

/** "Add to groceries": a row per ingredient, ticked as the api says, posting the ticked ones. */
function grocerySheet(recipeId: string, logged: RecipeLoggedView): string {
    const rows = logged.rows.map((row) => {
        const amount =
            row.amount != null && row.unit != null
                ? formatRecipeAmountParts(row.amount, row.unit)
                : "";
        const state = groceryRowState(row);
        return itemRow({
            title: row.name,
            subtitle: state,
            value: amount !== "" ? amount : undefined,
            lead: {
                kind: "checkbox",
                label: [row.name, state, amount].filter(Boolean).join(", "),
                checked: row.ticked,
                name: "pick",
                value: encodeGroceryPick({
                    foodId: row.foodId,
                    amount: row.amount,
                    unit: row.unit,
                    ticked: row.ticked,
                    name: row.name,
                }),
            },
        });
    });
    const err = logged.error
        ? `<p class="fd-recipe-error" role="alert">${esc(logged.error)}</p>`
        : "";
    const body = `<form id="${RECIPE_GROCERY_FORM_ID}" method="post" action="/recipes/${esc(recipeId)}/log/add-missing">
${err}<input type="hidden" name="from" value="${esc(logged.from)}"><input type="hidden" name="to" value="${esc(logged.to)}"><input type="hidden" name="log_key" value="${esc(logged.logKey)}"><input type="hidden" name="submit_key" value="${esc(logged.submitKey)}">
${String(sheetSection({ kind: "rows", content: listGroup({ rows, label: "Ingredients" }) }))}
</form>`;
    return sheet({
        id: RECIPE_GROCERY_SHEET_ID,
        placement: "dialog",
        header: {
            kind: "title",
            title: "Add to groceries",
            subtitle: `Logged ${loggedDays(logged)}`,
        },
        body: raw(body),
        actions: {
            kind: "single",
            primary: {
                label: "Add to groceries",
                type: "submit",
                form: RECIPE_GROCERY_FORM_ID,
            },
        },
        openOnLoad: logged.open === true,
        focus: "panel",
    });
}

/** Whose portions the "N portions" line counts: the viewer's, or the person whose version is shown. */
function portionsFor(view: RecipeDetailV2View): string {
    const picker = view.versions;
    return picker &&
        picker.viewing !== "base" &&
        picker.viewing !== picker.viewerId
        ? picker.viewingName
        : "you";
}

function servingsMeta(portions: number): string {
    return portions === 1 ? "1 serving" : `${portions} servings`;
}

/**
 * What is left on a draft: that it is not saved, when it goes, and what the
 * check still finds. A problem about an ingredient is that row's warning icon
 * and one about an unreadable line is that line's row here, with Resolve and
 * Drop; the rest (the name, the steps) are listed. The draft bar's Save
 * answers it.
 */
function draftCard(
    draft: NonNullable<RecipeDetailV2View["draft"]>,
    editing: IngredientEditView,
): string {
    const day = draftDayLabel(draft.expiresOn);
    const expires = day ? ` It is deleted on ${day} unless you save it.` : "";
    const lines = importLinesOf(draft.problems);
    const rest = draft.problems.filter((p) => !p.line && !p.ingredientId);
    const marked = draft.problems.some((p) => p.ingredientId);
    const left =
        draft.problems.length === 0
            ? `<p class="fd-recipe-caption">It passes the check and is ready to save.</p>`
            : `${
                  rest.length > 0
                      ? `<p class="fd-recipe-caption">Fix these before you save it:</p><ul class="fd-recipe-draft__problems">${rest.map((p) => `<li>${esc(p.message)}</li>`).join("")}</ul>`
                      : ""
              }${unreadableLines(editing, lines)}${
                  marked
                      ? `<p class="fd-recipe-caption">An ingredient marked with a warning needs a look before you save it.</p>`
                      : ""
              }`;
    return `<section class="fd-recipe-draft" id="fd-recipe-draft" aria-label="Draft">
<p class="fd-recipe-draft__lead">Not saved yet.${esc(expires)}</p>
${left}
</section>`;
}

/**
 * The bar at the foot of the phone (and under the Detail bar on desktop):
 * Log and Cook on a saved recipe; on a draft the draft bar, which is Save
 * and how many things are left to fix.
 */
function actionBar(view: RecipeDetailV2View, recipeId: string): Html {
    if (view.draft) {
        if (!view.draft.canSave) return raw("");
        const left = view.draft.problems.length;
        const status =
            left === 0
                ? "Ready to save"
                : left === 1
                  ? "1 thing to fix"
                  : `${left} things to fix`;
        return raw(
            `<div class="fd-recipe-bar fd-recipe-bar--draft" id="fd-recipe-draft-bar"><p class="fd-recipe-bar__status">${esc(status)}</p><form method="post" action="/recipes/${esc(recipeId)}/save" class="fd-recipe-bar__form">${view.draft.leaveGuard ? '<input type="hidden" name="imported" value="1">' : ""}${button({ label: "Save", variant: "primary", type: "submit" })}</form></div>`,
        );
    }
    const buttons = [
        view.log
            ? button({
                  label: "Log",
                  attrs: {
                      command: "show-modal",
                      commandfor: RECIPE_LOG_SHEET_ID,
                  },
              })
            : "",
        view.cook
            ? button({
                  label: "Cook",
                  variant: "primary",
                  attrs: { command: "show-modal", commandfor: COOK_SHEET_ID },
              })
            : "",
    ];
    if (!view.log && !view.cook) return raw("");
    return raw(
        `<div class="fd-recipe-bar" id="fd-recipe-cook-heading">${join(buttons)}</div>`,
    );
}

/**
 * The Detail bar's ⋯: Share (with `mcp-share-links` on) and the viewer's
 * star on a saved recipe, Discard on a draft. With nothing to offer there is
 * no ⋯, and the bar keeps its title centred.
 */
function detailMenu(view: RecipeDetailV2View): Html | null {
    const items: MenuItem[] = [];
    if (view.draft) {
        if (view.draft.canDiscard) {
            items.push({
                kind: "destructive",
                label: "Discard draft",
                confirmLabel: "Discard",
                action: `/recipes/${view.recipe.id}/discard`,
            });
        }
    } else {
        if (view.share) {
            items.push({
                kind: "opens",
                label: "Share",
                sheetId: RECIPE_SHARE_SHEET_ID,
            });
        }
        items.push({
            kind: "post",
            label: view.favourite
                ? "Remove from favourites"
                : "Add to favourites",
            action: `/recipes/${view.recipe.id}/favourite`,
            fields: { on: view.favourite ? "0" : "1", back: "recipe" },
        });
    }
    if (items.length === 0) return null;
    return menu({
        label: `Actions for ${view.recipe.name}`,
        anchor: "more",
        items,
    });
}

export function renderRecipeDetailBody(view: RecipeDetailV2View): string {
    const recipe = view.recipe;
    const time = recipeTimeLabel(recipe);
    const metaParts = [servingsMeta(recipe.yieldPortions)];
    if (time) metaParts.push(time);
    const source = recipeSourceHint(recipe.sourceUrl);
    if (source) metaParts.push(source);
    if (view.draft) metaParts.unshift("Draft");
    const more = detailMenu(view);
    const detail = detailBar({
        back: { href: "/recipes", label: "Back to recipes" },
        ...(more ? { trailing: { slot: more } } : { balance: true }),
    });
    const title = pageHeader({
        title: recipe.name,
        subtitle: metaParts.join(" · "),
    });
    const pageError =
        view.error &&
        // An open sheet holds its own error; with no sheet to hold it (the
        // lines are not the viewer's to edit here) the page says it.
        !(view.edit && view.editable) &&
        (view.draft ||
            (!view.cook?.open &&
                !view.log?.open &&
                !view.share?.open &&
                !view.logged?.open))
            ? `<p class="fd-recipe-error" role="alert">${esc(view.error)}</p>`
            : "";
    const header = join([
        detail,
        actionBar(view, recipe.id),
        raw(
            `<div class="fd-recipe-head">${String(title)}${loggedLine(view.logged)}</div>`,
        ),
    ]);
    const left = raw(
        `${pageError}${view.draft ? draftCard(view.draft, ingredientEditView(view)) : ""}${renderMentionCards(recipe.id, view.mentions)}${macrosBlock(view.macrosPerPortion, view.portionCount, perServingCaption(view), portionsFor(view))}${ingredientsSection(view)}`,
    );
    const right = raw(instructionsHtml(recipe.instructions, view.mentions));
    const layout = pageLayout({
        layout: "two-columns",
        className: "fd-recipe-layout",
        header,
        left,
        right,
    });
    return `<div class="fd-recipe-detail">
${String(layout)}
${view.cook && !view.draft ? renderCookSheet(view.cook) : ""}
${view.log && !view.draft ? renderRecipeLogSheet(view.log) : ""}
${view.logged?.canAdd && view.logged.rows.length > 0 && !view.draft ? grocerySheet(recipe.id, view.logged) : ""}
${view.draft?.leaveGuard && view.draft.canDiscard ? leaveSheet(recipe.id, view.draft.expiresOn) : ""}
${renderIngredientSheets(ingredientEditView(view), view.ingredients, new Set(view.onList ?? []), importLinesOf(view.draft?.problems ?? []))}
${
    view.share && !view.draft
        ? renderShareSheet({
              id: RECIPE_SHARE_SHEET_ID,
              action: `/recipes/${recipe.id}/share`,
              title: `Share ${recipe.name}`,
              what: "recipe",
              open: view.share.open,
              error: view.share.open ? view.error : undefined,
          })
        : ""
}
</div>`;
}

export function renderRecipeDetailV2Page(view: RecipeDetailV2View): string {
    return renderAppShell({
        ...view.chrome,
        title: view.recipe.name,
        active: "recipes",
        body: renderRecipeDetailBody(view),
    });
}
