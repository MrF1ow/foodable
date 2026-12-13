// The Recipes pages on the api: the list, a recipe's page, its compare
// page, the cook sheet, This week (Recipes and Today) and Settings › Household ›
// Shared links. Each reads one composite view (`/api/v1/views/recipe-pages/*`,
// `/settings/shared-links`) with the viewer in it; the page is worked out from
// those rows by today's pure recipe and plan functions over read-only readers
// (`view/recipes.ts`), so it renders as it did from the TS stores. The shell's
// chrome (notices, bell) still loads through `attention.ts` (the web's call).
import type { Context } from "hono";
import {
    catalogOf,
    effectiveFoodsOf,
    fridgeOf,
    groceryOf,
    type Catalog,
} from "../view/kitchen.js";
import {
    draftRecipesOf,
    foodsReader,
    fridgeReader,
    recipeSetOf,
    recipesReader,
    savedRecipesOf,
    variantsReader,
    type RecipeSet,
} from "../view/recipes.js";
import { weekPlanViewOf } from "./loaders-plan.js";
import { newId } from "../view/lib/ids.js";
import { groceryFamilyOf } from "../view/lib/grocery.js";
import { usualProductRows } from "../view/lib/foods.js";
import type { FridgeSnapshot } from "../view/lib/fridge.js";
import { alreadyHaveTag } from "../view/lib/linking.js";
import {
    gapFromNotice,
    getRecipeView,
    isRecipeDraft,
    macrosForPerson,
    RecipeInputError,
    recipeFilters,
    recipeNotices,
    type Recipe,
    type RecipeIngredient,
    type RecipeView,
} from "../view/lib/recipes.js";
import { verifyRecipe } from "../view/lib/recipe-import.js";
import { compareVersions, previewReset } from "../view/lib/recipe-variants.js";
import {
    applyFilters,
    matchesRecipeQuery,
    parseFilterParam,
} from "../view/lib/recipe-filters.js";
import { recipeMentionWarnings } from "../view/lib/recipe-mentions-check.js";
import type { MentionWarning } from "../view/lib/recipe-mentions.js";
import {
    isCookPreviewUnavailable,
    previewCookRecipe,
    type CookPreview,
} from "../view/lib/stock.js";
import { isPlanDate, type PlanSlot } from "../view/lib/plan.js";
import { dateInTz, guessMealType, validateTz } from "../view/lib/tz.js";
import type { ApiSchemas } from "@foodable/contract";
import { ApiCallError, unwrap, webApi } from "./api.js";
import { kitchenBase, rowId } from "./kitchen-api.js";
import type { HouseholdMember, MemberRole } from "../view/lib/household.js";
import { notFoundHtml } from "./gates.js";
import { viewerMay } from "./middleware.js";
import {
    RECIPE_LIST_VIEW,
    RECIPE_PAGE_VIEW,
    RECIPE_WEEK_VIEW,
    SETTINGS_SHARED_LINKS_VIEW,
    apiView,
} from "./views-api.js";
import {
    recipesSearchTerm,
    renderRecipesListV2Page,
} from "./pages/v2/recipes-list.js";
import {
    groupRecipeIngredientsByPlace,
    ingredientVersionNote,
    renderRecipeDetailV2Page,
    type RecipeLoggedView,
    type RecipeVersionPicker,
} from "./pages/v2/recipes-page.js";
import { renderRecipeCompareV2Page } from "./pages/v2/recipes-page-compare.js";
import {
    COOK_SHEET_ID,
    type CookPerson,
    type CookSheetView,
    type CookSlot,
    type RecipeLogSheetView,
} from "./pages/v2/recipes-page-cook.js";
import {
    INGREDIENT_ADD_SHEET_ID,
    ingredientSheetId,
    type RecipeIngredientEditState,
    type RecipeLineProblem,
} from "./pages/v2/recipes-page-ingredients.js";
import { RECIPE_SHARE_SHEET_ID } from "./pages/v2/share-sheet.js";
import {
    buildSharedLinkRows,
    renderSharedLinksPage,
} from "./pages/v2/settings-household-shared-links.js";
import {
    PLAN_SHEET_ID,
    withPlanEditDraft,
    type PlanEditDraft,
    type PlanSheetView,
    type WeekPlanView,
} from "./pages/v2/recipes-plan.js";
import type { RecipeSourceKind } from "../view/lib/recipe-import.js";

type RecipePage = NonNullable<ApiSchemas["RecipePageView"]["page"]>;
type ApiMember = ApiSchemas["MemberDirectory"]["members"][number];

/** The api's member directory as the recipe pages read it. */
function membersOf(
    directory: readonly ApiMember[],
    householdId: string,
): HouseholdMember[] {
    return directory.map((m) => ({
        householdId,
        userId: m.user_id,
        role: m.role as MemberRole,
        displayName: m.display_name,
    }));
}

/** The refusal Compare versions gives a member (`household.align_recipe_versions`). */
const ALIGN_REFUSAL = "Only the household owner or an admin can do that.";

export type RecipesListOpts = {
    error?: string;
    q?: string;
    filter?: string;
    importUrl?: string;
    importError?: string;
    importErrorReason?: string;
    importDuplicateRecipeId?: string;
    importPasteStep?: boolean;
    importPasteText?: string;
    importCredit?: string;
    importWebsiteError?: string;
    importSourceKind?: RecipeSourceKind;
    importSourceLabel?: string;
    importTextOrigin?: "shared" | "pasted";
    importTextOnly?: boolean;
    importWebsiteUrl?: string;
    importShowRetry?: boolean;
    importRetryDisabled?: boolean;
    /** v2: a recipe pasted from another Foodable that could not be imported. */
    sharedImport?: {
        error?: string;
        reason?: string;
        input?: string;
        via?: "field" | "form";
    };
    /** v2: picking a recipe for this day (`?plan_date=`). */
    planDate?: string;
    /** v2: a plan move that failed its checks: its edit sheet opens with this. */
    planEdit?: PlanEditDraft;
};

/**
 * The day a draft is deleted on, in the household's zone, or null when it has
 * no expiry. A UTC date would be a day off for a household west of UTC.
 */
function draftExpiryDay(
    expiresAt: string | null | undefined,
    timezone: string,
): string | null {
    if (!expiresAt) return null;
    return dateInTz(new Date(expiresAt), timezone);
}

/**
 * The drafts the Recipes list shows, each with its expiry day: the viewer's
 * own, or every draft in the household for the owner, who may discard any.
 */
function viewerDrafts(
    set: RecipeSet,
    viewerUserId: string,
    seesAll: boolean,
    timezone: string,
): { id: string; name: string; expiresOn: string | null }[] {
    return draftRecipesOf(set)
        .filter((recipe) => seesAll || recipe.creatorId === viewerUserId)
        .map((recipe) => ({
            id: recipe.id,
            name: recipe.name,
            expiresOn: draftExpiryDay(recipe.draftExpiresAt, timezone),
        }));
}

export async function renderRecipesListPage(
    c: Context,
    opts: RecipesListOpts = {},
): Promise<{ status: 200 | 403; html: string }> {
    const base = await kitchenBase(c, RECIPE_LIST_VIEW);
    if ("html" in base) return base;
    const { page, chrome, viewer } = base;
    const viewerUserId = viewer.userId;
    const v2Query = opts.q?.trim() ?? "";
    const v2Filters = parseFilterParam(opts.filter);
    const set = recipeSetOf(page.recipes);
    const recipes = savedRecipesOf(set);
    const allIngredients = set.ingredients;
    const fridge = fridgeOf(page.fridge);
    const catalog = catalogOf(page.foods);
    const foodsById = effectiveFoodsOf(catalog, [
        ...allIngredients.map((row) => row.foodId),
        ...fridge.items.map((item) => item.foodId),
    ]);
    const ingredientsByRecipe = new Map<string, RecipeIngredient[]>();
    for (const row of allIngredients) {
        const list = ingredientsByRecipe.get(row.recipeId) ?? [];
        list.push(row);
        ingredientsByRecipe.set(row.recipeId, list);
    }
    const stock = fridge.items.map((item) => ({
        quantity: item.quantity,
        foodId: item.foodId,
    }));
    const rows = recipes.map((recipe) => {
        const ingredients = ingredientsByRecipe.get(recipe.id) ?? [];
        return {
            recipe,
            ingredients,
            macrosPerPortion: macrosForPerson(
                ingredients,
                recipe.yieldPortions,
                1,
                foodsById,
            ),
        };
    });
    const flags = recipeFilters(rows, stock, foodsById);
    const favouriteIds = new Set(set.favouriteIds);
    const cards = rows.map((row, index) => ({
        recipe: row.recipe,
        flags: flags[index]!,
        favourite: favouriteIds.has(row.recipe.id),
        macrosPerPortion: row.macrosPerPortion,
        missingNames: row.ingredients
            .filter((ingredient) => {
                const tag = alreadyHaveTag(
                    {
                        quantity: ingredient.quantity,
                        foodId: ingredient.foodId,
                    },
                    stock,
                    foodsById,
                );
                return tag?.cover !== "full";
            })
            .map((ingredient) => ingredient.displayName),
    }));
    const kept = new Set(
        applyFilters(
            recipes.filter((recipe) =>
                matchesRecipeQuery(recipe, recipesSearchTerm(v2Query)),
            ),
            v2Filters,
            {
                flags: new Map(
                    cards.map((card) => [card.recipe.id, card.flags]),
                ),
                favouriteIds,
            },
        ).map((recipe) => recipe.id),
    );
    const filtered = cards.filter((card) => kept.has(card.recipe.id));
    const loadedWeek = await weekPlanViewOf({
        week: page.week,
        recipes: set,
        fridge,
        catalog,
    });
    const week = opts.planEdit
        ? (withPlanEditDraft(loadedWeek, opts.planEdit) ?? loadedWeek)
        : loadedWeek;
    return {
        status: 200,
        html: renderRecipesListV2Page({
            chrome,
            query: v2Query,
            filters: v2Filters,
            cards: filtered,
            totalCount: recipes.length,
            week,
            planDate:
                opts.planDate && isPlanDate(opts.planDate)
                    ? opts.planDate
                    : undefined,
            importError: opts.importError,
            importErrorReason: opts.importErrorReason,
            importPasteStep: opts.importPasteStep,
            importUrl: opts.importUrl,
            importPasteText: opts.importPasteText,
            importWebsiteError: opts.importWebsiteError,
            importWebsiteUrl: opts.importWebsiteUrl,
            importShowRetry: opts.importShowRetry,
            importRetryDisabled: opts.importRetryDisabled,
            importTextOnly: opts.importTextOnly,
            importTextOrigin: opts.importTextOrigin,
            importDuplicateRecipeId: opts.importDuplicateRecipeId,
            importCredit: opts.importCredit,
            importSourceKind: opts.importSourceKind,
            importSourceLabel: opts.importSourceLabel,
            sharedImport: opts.sharedImport,
            sharedImportEnabled: chrome.flags.mcpShareLinks,
            drafts: viewerDrafts(
                set,
                viewerUserId,
                viewerMay(viewer, "recipe.delete_any"),
                page.week.timezone,
            ),
        }),
    };
}

/** This week for Today: the plans of the next seven days and what they need. */
export async function loadTodayWeek(c: Context): Promise<WeekPlanView> {
    const view = await apiView(c, RECIPE_WEEK_VIEW);
    const page = view.page;
    if (!page) throw new Error("This week needs a household.");
    return weekPlanViewOf({
        week: page.week,
        recipes: recipeSetOf(page.recipes),
        fridge: fridgeOf(page.fridge),
        catalog: catalogOf(page.foods),
    });
}

/** A recipe's page rows, read once per request; the `recipe_id` a form names goes through `rowId`. */
export function recipePageView(c: Context, recipeId: string) {
    return apiView(c, RECIPE_PAGE_VIEW, { recipe_id: rowId(recipeId) });
}

/** What the cook sheet and the cook confirm read from a recipe page's rows. */
export type CookRows = {
    householdId: string;
    set: RecipeSet;
    fridge: FridgeSnapshot;
    catalog: Catalog;
};

export function cookRowsOf(householdId: string, page: RecipePage): CookRows {
    return {
        householdId,
        set: recipeSetOf(page.recipes),
        fridge: fridgeOf(page.fridge),
        catalog: catalogOf(page.foods),
    };
}

/**
 * What cooking `servings` portions of a recipe takes from the kitchen, as the
 * cook sheet shows it. A recipe or ingredient the cook cannot run on is a
 * message, not a thrown page: the sheet says so and the confirm reports it too.
 */
export async function loadCookPreview(
    rows: CookRows,
    recipeId: string,
    servings: number,
    /** The member whose version is cooked; absent cooks the base. */
    version?: string,
): Promise<{
    preview: CookPreview | null;
    error?: string;
    /** Where each fridge item the cook takes from is kept, by item id. */
    places: Map<string, string>;
}> {
    try {
        const preview = await previewCookRecipe(
            recipesReader(rows.set),
            fridgeReader(rows.fridge),
            foodsReader(rows.catalog),
            {
                householdId: rows.householdId,
                recipeId,
                totalPortions: servings,
                ...(version
                    ? {
                          memberPortions: [
                              { userId: version, portions: servings },
                          ],
                          variants: variantsReader(rows.set.overrides),
                      }
                    : {}),
            },
        );
        const places = new Map<string, string>();
        if (preview.lines.length > 0) {
            const locations = new Map(
                rows.fridge.locations.map((loc) => [loc.id, loc.name]),
            );
            for (const item of rows.fridge.items) {
                const name = locations.get(item.locationId);
                if (name) places.set(item.id, name);
            }
        }
        return { preview, places };
    } catch (err) {
        if (isCookPreviewUnavailable(err)) {
            return { preview: null, error: err.message, places: new Map() };
        }
        throw err;
    }
}

function planSheetView(
    today: string,
    recipeId: string,
    recipe: { name: string; yieldPortions: number },
    values: {
        open?: boolean;
        date?: string;
        slot?: string;
        servings?: number;
        repeat?: string;
        days?: number[];
    } = {},
    error: string | undefined,
    failed: boolean,
): PlanSheetView {
    const date = values.date ?? today;
    return {
        recipeId,
        recipeName: recipe.name,
        yieldPortions: recipe.yieldPortions,
        today,
        date: isPlanDate(date) || failed ? date : today,
        slot: values.slot ?? "dinner",
        servings:
            values.servings != null &&
            Number.isFinite(values.servings) &&
            values.servings > 0
                ? values.servings
                : recipe.yieldPortions,
        repeat: values.repeat,
        days: values.days,
        open: values.open === true || failed,
        error,
    };
}

/**
 * What the steps mention that the ingredients lack, for the recipe page. It is
 * advice beside a page that works without it, so a lookup that fails is logged
 * and the page renders without the cards.
 */
async function recipeMentionsForPage(
    rows: CookRows,
    view: RecipeView,
): Promise<MentionWarning[]> {
    try {
        return await recipeMentionWarnings(
            {
                recipes: recipesReader(rows.set),
                foods: foodsReader(rows.catalog),
            },
            rows.householdId,
            view.id,
            { recipe: view, ingredients: view.ingredients },
        );
    } catch (err) {
        console.error(
            `[recipes] mention warnings for ${view.id} failed: ${err instanceof Error ? err.message : String(err)}`,
        );
        return [];
    }
}

/** What the check finds on a draft's base recipe now: a sentence each, and the ingredient or import line it is about. */
function draftProblems(set: RecipeSet, recipeId: string): RecipeLineProblem[] {
    const recipe = set.recipes.find((row) => row.id === recipeId);
    if (!recipe) return [];
    const ingredients = set.ingredients.filter(
        (row) => row.recipeId === recipeId,
    );
    const importRow = set.imports.find((row) => row.recipeId === recipeId);
    return verifyRecipe(recipe, ingredients, importRow ?? null).problems.map(
        (p) => ({
            message: p.message,
            ingredientId: p.ingredientId,
            line: p.line,
        }),
    );
}

/**
 * The whose-version pull-down's data. A household of one with no changes of
 * their own has nothing to pick, so the caption stays plain; viewing the base
 * always keeps the way back.
 */
function versionPicker(input: {
    viewerId: string;
    viewing: string;
    viewingName: string;
    changeCount: number;
    members: readonly { userId: string; displayName: string }[];
    canCompare: boolean;
}): RecipeVersionPicker | undefined {
    if (
        input.members.length < 2 &&
        input.changeCount === 0 &&
        input.viewing !== "base"
    ) {
        return undefined;
    }
    return {
        viewerId: input.viewerId,
        viewing: input.viewing,
        viewingName: input.viewingName,
        changeCount: input.changeCount,
        people: input.members.map((member) => ({
            userId: member.userId,
            name: member.displayName,
        })),
        canCompare: input.canCompare,
    };
}

/** Two decimals, as the stepper's servings read. */
function tidyPortions(n: number): number {
    return Math.round(n * 100) / 100;
}

/**
 * The people rows of the cook sheet and the Log sheet: every household member
 * with their saved portions (1 when none). `typed` is a refused form's own
 * ticks and portions; `mealPortions` the people who have the recipe in the meal
 * Today's Cooked it started from (ticked, at what that meal holds); otherwise
 * everyone starts ticked, except a person the api says already has the recipe
 * in a meal today (`eatenToday`), who starts unticked.
 */
export function cookPeopleOf(opts: {
    members: readonly { userId: string; displayName: string }[];
    saved: ReadonlyMap<string, number>;
    typed?: readonly { memberId: string; portions: number }[];
    mealPortions?: ReadonlyMap<string, number>;
    eatenToday?: ReadonlySet<string>;
}): CookPerson[] {
    const typed = opts.typed
        ? new Map(opts.typed.map((p) => [p.memberId.toLowerCase(), p.portions]))
        : null;
    return opts.members.map((member) => {
        const id = member.userId.toLowerCase();
        const saved = opts.saved.get(id) ?? 1;
        const base = { memberId: member.userId, name: member.displayName };
        if (typed) {
            return {
                ...base,
                checked: typed.has(id),
                portions: typed.get(id) ?? saved,
            };
        }
        if (opts.mealPortions) {
            const held = opts.mealPortions.get(id);
            return {
                ...base,
                checked: held != null,
                portions: held ?? saved,
            };
        }
        return {
            ...base,
            checked: opts.eatenToday?.has(id) !== true,
            portions: saved,
        };
    });
}

/** The portions the ticked people hold: where the cook sheet's servings start. */
function checkedPortions(people: readonly CookPerson[]): number {
    return tidyPortions(
        people.reduce((sum, p) => (p.checked ? sum + p.portions : sum), 0),
    );
}

const DAY_SHAPE = /^\d{4}-\d{2}-\d{2}$/;
const SLOTS: readonly string[] = ["breakfast", "lunch", "dinner", "snack"];

export type RecipeDetailOpts = {
    member?: string;
    error?: string;
    openModalId?: string;
    /** v2: open the cook sheet on load (`?cook=1`, or after a failed confirm). */
    openCook?: boolean;
    /** v2: the stepper value a failed confirm re-renders with. */
    cookServings?: number;
    /**
     * The address names the meal Today's Cooked it started from: its day and meal
     * (the people who have the recipe there start ticked) and, with `logOnly`
     * (`log=0`), the sheet offers only Cooked it, as the meal is already logged.
     */
    cookMeal?: { date: string; mealType?: string; logOnly: boolean };
    /** What a refused cook confirm had: who was ticked at what portions, and the meal. */
    cookForm?: {
        people: { memberId: string; portions: number }[];
        mealType?: string;
        logOnly: boolean;
        mealDate?: string;
    };
    /** The Log sheet: open on load (a refused log), and what the refused log had. */
    log?: {
        open?: boolean;
        date?: string;
        through?: string;
        slot?: string;
        people?: { memberId: string; portions: number }[];
    };
    /** The days a Log just wrote (`?logged=`): the page offers what they lack. */
    logged?: { from: string; to: string };
    /** v2: the Add to plan sheet: open on load (`?plan=1`, or after a failed add), and the values a failed add re-renders with. */
    plan?: {
        open?: boolean;
        date?: string;
        slot?: string;
        servings?: number;
        repeat?: string;
        days?: number[];
    };
    didYouMean?: import("./components/did-you-mean.js").DidYouMeanModal;
    /** The address carries `imported=1`: the importer's first landing on a draft. */
    imported?: boolean;
    /** An ingredient sheet to open on load, with its refusal and what was typed (a refused edit, add or resolve). */
    edit?: RecipeIngredientEditState;
    /** The address names an ingredient (`?ingredient=`): its edit sheet opens on load. */
    openIngredient?: string;
    /** The address asks for Add ingredient (`?add=1`): its sheet opens on load. */
    openAdd?: boolean;
};

export async function renderRecipeDetailRoute(
    c: Context,
    recipeId: string,
    opts: RecipeDetailOpts = {},
): Promise<{ status: 200 | 403 | 404; html: string }> {
    const base = await kitchenBase(c, RECIPE_PAGE_VIEW, {
        recipe_id: rowId(recipeId),
    });
    if ("html" in base) return base;
    const { page, chrome, viewer, profile } = base;
    const viewerUserId = viewer.userId;
    const householdId = base.member.householdId;
    const members = membersOf(page.members.members, householdId);
    const rows = cookRowsOf(householdId, page);
    const { set, fridge, catalog: foodCatalog } = rows;
    const recipes = recipesReader(set);
    // Whose version is shown: the viewer's own unless the address names
    // another member, or `base` for the recipe as everyone starts from it.
    const asked = (opts.member ?? "").toLowerCase();
    const named = members.find(
        (member) => member.userId.toLowerCase() === asked,
    );
    const viewing = asked === "base" ? "base" : (named?.userId ?? viewerUserId);
    let view;
    try {
        view = await getRecipeView(
            recipes,
            householdId,
            recipeId,
            viewing === "base" ? viewerUserId : viewing,
            viewing === "base" ? undefined : variantsReader(set.overrides),
        );
    } catch (err) {
        if (err instanceof RecipeInputError) {
            const list = await renderRecipesListPage(c, {
                error: err.message,
            });
            return { status: 404, html: list.html };
        }
        throw err;
    }
    const catalog = effectiveFoodsOf(
        foodCatalog,
        view.ingredients.map((row) => row.foodId),
    );
    const macros = macrosForPerson(
        view.ingredients,
        view.yieldPortions,
        view.portionCount,
        catalog,
    );
    const macrosPerPortion = macrosForPerson(
        view.ingredients,
        view.yieldPortions,
        1,
        catalog,
    );
    const allFoods = foodCatalog.foods;
    const notices = recipeNotices(recipeId, view.ingredients, catalog);
    // What a line of the shown version says about the base: the person who
    // changed it, and what it was.
    const baseLines = view.variant
        ? new Map(
              set.ingredients
                  .filter((row) => row.recipeId === recipeId)
                  .map((row) => [row.id, row]),
          )
        : new Map<string, RecipeIngredient>();
    const viewingName =
        viewing === "base"
            ? "Base"
            : (members.find((member) => member.userId === viewing)
                  ?.displayName ?? "");
    const ingredientRows = view.ingredients.map((row) => {
        const effective = row.foodId ? catalog.get(row.foodId) : null;
        let displayName = row.displayName;
        if (effective?.product) {
            displayName = `${row.displayName} · ${effective.product.name}`;
        }
        const versionNote = row.change
            ? ingredientVersionNote(
                  viewing === viewerUserId ? "Yours" : `${viewingName}'s`,
                  row.change,
                  baseLines.get(row.id),
              )
            : undefined;
        return {
            ...row,
            displayName,
            foodName: effective?.name ?? row.displayName,
            defaultUnit: effective?.defaultUnit ?? "g",
            ...(versionNote ? { versionNote } : {}),
        };
    });
    // The lines may be edited when they are the base's own: a version with
    // changes has lines of its own, which the sheets would not reach.
    const editable = viewerMay(viewer, "recipe.edit") && view.variant == null;
    // The member view the address names, kept through the ingredient sheets: the
    // base, or another member (the viewer's own version needs no `member`).
    const memberView =
        viewing === "base"
            ? "base"
            : viewing !== viewerUserId
              ? viewing
              : undefined;
    const edit: RecipeIngredientEditState | undefined =
        opts.edit ??
        (editable && opts.openIngredient != null
            ? ingredientRows.some((row) => row.id === opts.openIngredient)
                ? { open: ingredientSheetId(opts.openIngredient) }
                : undefined
            : editable && opts.openAdd
              ? { open: INGREDIENT_ADD_SHEET_ID }
              : undefined);
    const foodsById = new Map(allFoods.map((f) => [f.id, f]));
    const familyIds = new Set<string>(catalog.keys());
    for (const item of fridge.items) {
        if (item.foodId) familyIds.add(item.foodId);
    }
    const familyFoodMap = new Map(
        [...familyIds]
            .map((id) => foodsById.get(id))
            .filter((f): f is NonNullable<typeof f> => f != null)
            .map((f) => [f.id, f]),
    );
    const ingredientGroups = groupRecipeIngredientsByPlace(
        ingredientRows,
        fridge.items,
        fridge.locations,
        familyFoodMap,
    );
    const listedFoodIds = new Set(
        groceryOf(page.grocery)
            .lines.filter((line) => !line.checked && line.foodId)
            .map((line) => line.foodId!),
    );
    const onList = ingredientRows.flatMap((row) => {
        const id = row.foodId;
        if (!id) return [];
        const food = foodsById.get(id);
        const covered = food
            ? groceryFamilyOf(food, allFoods).foodIds.some((member) =>
                  listedFoodIds.has(member),
              )
            : listedFoodIds.has(id);
        return covered ? [id] : [];
    });
    const defaultSlot = guessMealType(
        profile?.timezone && validateTz(profile.timezone)
            ? profile.timezone
            : "UTC",
    );
    let cook: CookSheetView | undefined;
    let logSheet: RecipeLogSheetView | undefined;
    let logged: RecipeLoggedView | undefined;
    // The cook follows the version shown: that person's amounts come off the
    // kitchen, and the portion logged is worked out from them too.
    const cookVersion = viewing === "base" ? undefined : viewing;
    if (view.verification !== "unverified") {
        // Each member's saved portions of this recipe, and who the api says has
        // it in a meal today (and on the day Today's Cooked it came from).
        const saved = new Map(
            page.recipes.portions
                .filter((row) => row.recipe_id === recipeId)
                .map((row) => [row.user_id.toLowerCase(), row.portion_count]),
        );
        let eaten = page.eaten.meals;
        let mealPortions: Map<string, number> | undefined;
        // A refused confirm of a sheet opened from a logged meal carries that
        // meal back in its form, so the chips still say who it was logged for.
        const cookMeal =
            opts.cookMeal ??
            (opts.cookForm?.logOnly && opts.cookForm.mealDate
                ? {
                      date: opts.cookForm.mealDate,
                      mealType: opts.cookForm.mealType,
                      logOnly: true,
                  }
                : undefined);
        if (cookMeal && DAY_SHAPE.test(cookMeal.date)) {
            try {
                eaten = (
                    await unwrap(
                        webApi(c).GET(
                            "/api/v1/recipes/recipes/{recipe_id}/eaten",
                            {
                                params: {
                                    path: { recipe_id: rowId(recipeId) },
                                    query: { date: cookMeal.date },
                                },
                            },
                        ),
                    )
                ).meals;
                const slot =
                    cookMeal.mealType && SLOTS.includes(cookMeal.mealType)
                        ? cookMeal.mealType
                        : undefined;
                mealPortions = new Map();
                for (const row of eaten) {
                    if (row.day !== cookMeal.date) continue;
                    if (slot && row.meal_type !== slot) continue;
                    const id = row.user_id.toLowerCase();
                    mealPortions.set(
                        id,
                        tidyPortions(
                            (mealPortions.get(id) ?? 0) + row.portions,
                        ),
                    );
                }
            } catch (err) {
                // A day the api will not read: the sheet opens as from Recipes.
                if (!(err instanceof ApiCallError)) throw err;
            }
        }
        const eatenToday = new Set(
            page.eaten.meals.map((row) => row.user_id.toLowerCase()),
        );
        const people = cookPeopleOf({
            members,
            saved,
            // A sheet that logs nothing posts no people: it was not their ticks.
            typed: opts.cookForm?.logOnly ? undefined : opts.cookForm?.people,
            mealPortions,
            eatenToday,
        });
        const ticked = checkedPortions(people);
        const servings =
            opts.cookServings != null &&
            Number.isFinite(opts.cookServings) &&
            opts.cookServings > 0
                ? opts.cookServings
                : ticked > 0
                  ? ticked
                  : view.yieldPortions;
        const {
            preview,
            error: previewError,
            places,
        } = await loadCookPreview(rows, recipeId, servings, cookVersion);
        const open =
            opts.openCook === true || opts.openModalId === COOK_SHEET_ID;
        cook = {
            recipeId,
            recipeName: view.name,
            servings,
            yieldPortions: view.yieldPortions,
            preview,
            previewError,
            people,
            ateIt: !(opts.cookForm?.logOnly ?? opts.cookMeal?.logOnly ?? false),
            mealDate: opts.cookForm?.mealDate ?? opts.cookMeal?.date,
            loggedSlot:
                cookMeal?.mealType && SLOTS.includes(cookMeal.mealType)
                    ? (cookMeal.mealType as CookSlot)
                    : undefined,
            today: page.upcoming.today,
            version: cookVersion,
            places,
            submitKey: newId(),
            open,
            error: open ? opts.error : undefined,
        };
        const logOpen = opts.log?.open === true;
        logSheet = {
            recipeId,
            recipeName: view.name,
            today: page.upcoming.today,
            date: opts.log?.date ?? page.upcoming.today,
            through: opts.log?.through ?? "",
            slot: (opts.log?.slot && SLOTS.includes(opts.log.slot)
                ? opts.log.slot
                : defaultSlot) as RecipeLogSheetView["slot"],
            // Everyone starts ticked, at their saved portions.
            people: cookPeopleOf({ members, saved, typed: opts.log?.people }),
            submitKey: newId(),
            open: logOpen,
            error: logOpen ? opts.error : undefined,
        };
        const days = opts.logged;
        if (days && DAY_SHAPE.test(days.from) && DAY_SHAPE.test(days.to)) {
            try {
                const lacking = await unwrap(
                    webApi(c).GET("/api/v1/recipes/missing-foods", {
                        params: { query: { from: days.from, to: days.to } },
                    }),
                );
                // The foods this recipe's meals in those days still lack.
                const foodIds = new Set<string>();
                for (const line of lacking.missing) {
                    if (
                        line.food_id != null &&
                        line.needed_by.some((n) => n.recipe_id === recipeId)
                    ) {
                        foodIds.add(line.food_id);
                    }
                }
                logged = {
                    from: days.from,
                    to: days.to,
                    missing: [...foodIds].map((foodId) => ({ foodId })),
                };
            } catch (err) {
                // A range the api will not read: the page shows no line.
                if (!(err instanceof ApiCallError)) throw err;
            }
        }
    }
    const timezone = page.upcoming.timezone;
    const planned: { date: string; slot: PlanSlot }[] = page.upcoming.plans
        .filter((p) => p.recipe_id === recipeId)
        .map((p) => ({ date: p.date, slot: p.slot }));
    return {
        status: 200,
        html: renderRecipeDetailV2Page({
            chrome,
            recipe: view,
            ingredients: ingredientRows,
            ingredientGroups,
            onList,
            macrosPerPortion: macrosPerPortion ?? macros,
            portionCount: view.portionCount,
            versions: isRecipeDraft(view)
                ? undefined
                : versionPicker({
                      viewerId: viewerUserId,
                      viewing,
                      viewingName,
                      changeCount: view.variant?.overrideCount ?? 0,
                      members,
                      canCompare: viewerMay(
                          viewer,
                          "household.align_recipe_versions",
                      ),
                  }),
            gaps: notices.map(gapFromNotice),
            editable,
            edit,
            member: memberView,
            usualFoodIds: usualProductRows({ foods: allFoods }).rows.map(
                (row) => row.food.id,
            ),
            favourite: set.favouriteIds.includes(recipeId),
            mentions: await recipeMentionsForPage(rows, view),
            cook,
            log: logSheet,
            logged,
            draft: isRecipeDraft(view)
                ? {
                      // Save needs recipe.edit; Discard is the importer's or
                      // the owner's, as on the discard route.
                      canSave: viewerMay(viewer, "recipe.edit"),
                      canDiscard:
                          view.creatorId === viewerUserId ||
                          viewerMay(viewer, "recipe.delete_any"),
                      // The guard is the importer's alone: an owner or admin
                      // looking at a member's draft is never held.
                      leaveGuard:
                          opts.imported === true &&
                          view.creatorId === viewerUserId,
                      problems: draftProblems(set, recipeId),
                      expiresOn: draftExpiryDay(view.draftExpiresAt, timezone),
                  }
                : undefined,
            share: chrome.flags.mcpShareLinks
                ? { open: opts.openModalId === RECIPE_SHARE_SHEET_ID }
                : undefined,
            planned,
            plan: planSheetView(
                page.upcoming.today,
                recipeId,
                view,
                opts.plan,
                opts.openModalId === PLAN_SHEET_ID ? opts.error : undefined,
                opts.openModalId === PLAN_SHEET_ID,
            ),
            error:
                opts.error ?? (editable ? undefined : refusalWithNoSheet(opts)),
        }),
    };
}

/**
 * What a refused ingredient write says when the page has no sheet to hold it
 * (the viewer's own version is showing, so its lines are not editable here):
 * the refusal itself, or what the similar-foods question asks, so a refusal
 * is never silent.
 */
function refusalWithNoSheet(opts: {
    edit?: RecipeIngredientEditState;
}): string | undefined {
    if (!opts.edit) return undefined;
    if (opts.edit.error) return opts.edit.error;
    return opts.edit.didYouMean
        ? "That name looks like a food you already have. Open the base recipe to pick which one."
        : "That change was not made.";
}

/**
 * Compare versions: how each member's version of a recipe differs from the
 * base, for the owner and admins (`household.align_recipe_versions`). A member
 * who asks anyway is refused on the recipe's own page.
 */
export async function renderRecipeCompareRoute(
    c: Context,
    recipeId: string,
    opts: {
        error?: string;
        /** Whose Make-theirs-the-base sheet opens, when they still have changes to use. */
        openFor?: string;
    } = {},
): Promise<{ status: 200 | 403 | 404; html: string }> {
    const base = await kitchenBase(c, RECIPE_PAGE_VIEW, {
        recipe_id: rowId(recipeId),
    });
    if ("html" in base) return base;
    const { page, chrome, viewer } = base;
    if (!viewerMay(viewer, "household.align_recipe_versions")) {
        const detail = await renderRecipeDetailRoute(c, recipeId, {
            error: ALIGN_REFUSAL,
        });
        return {
            status: detail.status === 200 ? 403 : detail.status,
            html: detail.html,
        };
    }
    const householdId = base.member.householdId;
    const set = recipeSetOf(page.recipes);
    const recipe: Recipe | undefined = set.recipes.find(
        (row) => row.id === recipeId,
    );
    if (!recipe) {
        const list = await renderRecipesListPage(c, {
            error: "Unknown recipe.",
        });
        return { status: 404, html: list.html };
    }
    const members = membersOf(page.members.members, householdId);
    const ingredients = set.ingredients.filter(
        (row) => row.recipeId === recipe.id,
    );
    const compare = compareVersions(
        { id: recipe.id, ingredients },
        set.overrides,
        members.map((member) => member.userId),
    );
    const recipes = recipesReader(set);
    const variants = variantsReader(set.overrides);
    const resetKeys = new Map<string, readonly string[]>();
    for (const version of compare.versions) {
        const preview = await previewReset(recipes, variants, {
            householdId,
            recipeId: recipe.id,
            userId: version.userId,
        });
        resetKeys.set(version.userId, preview.rowKeys);
    }
    return {
        status: 200,
        html: renderRecipeCompareV2Page({
            chrome,
            recipeId: recipe.id,
            recipeName: recipe.name,
            compare,
            people: members.map((member) => ({
                userId: member.userId,
                name: member.displayName,
                picture: chrome.identity?.avatarVersions?.get(member.userId),
                resetRowKeys: resetKeys.get(member.userId),
            })),
            error: opts.error,
            openFor: opts.error ? undefined : opts.openFor?.toLowerCase(),
        }),
    };
}

/**
 * Settings › Household › Shared links. With `mcp-share-links` off the page is
 * not there (a 404), as are the links it would list.
 */
export async function renderSharedLinksRoute(
    c: Context,
    opts: { error?: string } = {},
): Promise<{ status: 200 | 403 | 404; html: string }> {
    const base = await kitchenBase(c, SETTINGS_SHARED_LINKS_VIEW);
    if ("html" in base) return base;
    const { page, chrome } = base;
    if (!chrome.flags.mcpShareLinks || !page.links) {
        return { status: 404, html: notFoundHtml() };
    }
    const members = membersOf(page.members.members, base.member.householdId);
    const links = page.links.links.map((link) => ({
        id: link.id,
        kind: link.kind,
        targetId: link.target_id ?? null,
        createdBy: link.created_by ?? null,
        createdAt: link.created_at,
        expiresAt: link.expires_at ?? null,
    }));
    const recipes = links.some((link) => link.kind === "recipe")
        ? savedRecipesOf(recipeSetOf(page.recipes))
        : [];
    return {
        status: 200,
        html: renderSharedLinksPage({
            chrome,
            links: buildSharedLinkRows(
                links,
                new Map(members.map((m) => [m.userId, m.displayName])),
                new Map(recipes.map((r) => [r.id, r.name])),
            ),
            timezone: page.timezone,
            error: opts.error,
        }),
    };
}
