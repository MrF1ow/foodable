import type { Context } from "hono";
import { kitchenBase } from "./kitchen-api.js";
import {
    KITCHEN_FRIDGE_VIEW,
    KITCHEN_GROCERIES_VIEW,
    KITCHEN_USUALS_VIEW,
    SETTINGS_DUPLICATES_VIEW,
    SETTINGS_SAVED_VIEW,
    SETTINGS_STORES_VIEW,
} from "./views-api.js";
import {
    allergenMembersOf,
    catalogOf,
    effectiveFoodsOf,
    foodOf,
    fridgeOf,
    groceryOf,
    scoreSettingsOf,
    storeRulesOf,
} from "../view/kitchen.js";
import { peekSiteMembership } from "../db/actor.js";
import {
    canManageHousehold,
    dashboardAccess,
    type HouseholdMember,
} from "../household.js";
import { getProfile, preferredWeightUnitFromProfile } from "../db/profiles.js";
import {
    getHouseholdMembership,
    listHouseholdMembers,
} from "../db/household.js";
import { foodDisplayScore } from "../domain/product-screen.js";
import {
    DEFAULT_SCORE_PRESET,
    SCORE_PRESET_LABELS,
    type ScoreWeights,
} from "../domain/product-score.js";
import {
    isUsableChoice,
    scoreSettingsForHousehold,
    scoreSettingsForViewer,
} from "../domain/score-settings.js";
import { ALLERGEN_LABELS } from "../domain/rules.js";
import {
    renderSettingsScoreHouseholdV2Page,
    renderSettingsScoreV2Page,
    type ScoreFormDraft,
} from "./pages/v2/settings-score.js";
import { formatQuantityDisplayParts } from "./display-quantity.js";
import { liveScoreSettingsStore } from "../db/score-settings.js";
import { liveRulesStore } from "../db/rules.js";
import {
    effectiveFoodsByIds,
    isUsualGroceryLine,
    matchFoodsByWords,
    usualProductRows,
    type Food,
    type PossibleDuplicatePair,
} from "../domain/foods.js";
import {
    findDuplicatePair,
    renderSettingsDuplicateCompareV2Page,
    renderSettingsDuplicatesV2Page,
    type DuplicateMergePost,
} from "./pages/v2/settings-duplicates.js";
import {
    plainFoodIdForUsualPicker,
    usualProductsPickerHref,
} from "./usual-products-path.js";
import type { Notice } from "../domain/notices.js";
import { defaultFreezeExpiry } from "../domain/fridge.js";
import {
    groceryAllergenWarning,
    matchGroceryAllergens,
} from "../domain/grocery.js";
import { alreadyHaveTag } from "../domain/linking.js";
import { listRecipes } from "../domain/recipes.js";
import {
    lowStockLevels,
    renderKitchenFridgeV2Page,
    type FridgeAddUsual,
    type KitchenFridgeFoodMeta,
} from "./pages/v2/kitchen-fridge.js";
import {
    groceryOpenLineCount,
    addStoreIdFromModal,
    isGroceryAddModal,
    lowLeftFromReason,
    renderKitchenGroceriesV2Page,
    type GroceryAllergenRetry,
    type GroceryLineView,
    type GroceryAddUsual,
    type KitchenGroceriesLineMeta,
    type PutAwayDraft,
} from "./pages/v2/kitchen-groceries.js";
import {
    usualAddFoundView,
    type UsualAddFound,
    type UsualAddTab,
    type UsualAddView,
} from "./pages/v2/kitchen-usuals-add.js";
import {
    kitchenUsualRowMeta,
    parseUsualsStoreFilter,
    renderKitchenUsualsV2Page,
    restockWeekdayLabel,
    usualScheduleLabel,
    type KitchenUsualsRowMeta,
} from "./pages/v2/kitchen-usuals.js";
import { renderSettingsStoresV2Page } from "./pages/v2/settings-stores.js";
import { renderSettingsStoreV2Page } from "./pages/v2/settings-stores-detail.js";
import {
    deleteMoveTarget,
    groceryLineCounts,
} from "../domain/grocery-sections.js";
import { GROCERY_SHARE_SHEET_ID } from "./pages/v2/share-sheet.js";
import { todayInTz, validateTz } from "../domain/tz.js";
import { fromGrams } from "../domain/units.js";
import { getLatestWeight } from "../db/nutrition.js";
import type { WeighInPrefill } from "./pages/v2/log-sheet.js";
import { loadToday, useSoonFor } from "./loaders-today.js";
import { listExpiring } from "../domain/stock.js";
import { parseTodayDateParam, renderTodayV2Page } from "./pages/v2/today.js";
import { viewerChromeWithAttention } from "./attention.js";
import { loadTodayWeek } from "./loaders-recipes.js";
export {
    loadCookPreview,
    renderRecipeCompareRoute,
    renderRecipeDetailRoute,
    renderRecipesListPage,
    renderSharedLinksRoute,
} from "./loaders-recipes.js";
import { recipeSetOf, recipesReader } from "../view/recipes.js";
import {
    withPlanEditDraft,
    type PlanEditDraft,
} from "./pages/v2/recipes-plan.js";
import { isDismissedIn } from "../domain/notice-dismissals.js";
import { groceryRestockNotices } from "../domain/restock.js";
import { renderSettingsSavedV2Page } from "./pages/v2/settings-saved.js";

/** Latest weight prefill for the member who is logging (always the viewer). */
export async function weighInPrefillForUser(
    userId: string,
): Promise<WeighInPrefill> {
    const [profile, latest] = await Promise.all([
        getProfile(userId),
        getLatestWeight(userId),
    ]);
    const unit = preferredWeightUnitFromProfile(profile) ?? "kg";
    const start =
        latest != null
            ? fromGrams(latest.weight_g, unit)
            : unit === "lb"
              ? 165
              : 75;
    return {
        weight: start,
        unit,
        preferredUnit: unit,
        lastWeightG: latest?.weight_g ?? null,
        lastLoggedAt: latest?.logged_at ?? null,
    };
}

export {
    createHouseholdFormHtml,
    forbiddenDashboardHtml,
    notAllowedHtml,
    notFoundHtml,
    refusalHtml,
} from "./gates.js";
import {
    createHouseholdFormHtml,
    forbiddenDashboardHtml,
    notAllowedHtml,
    notFoundHtml,
} from "./gates.js";

import { currentSiteViewer, viewerMay } from "./middleware.js";

type MemberGate =
    | { status: 200; viewer: HouseholdMember }
    | { status: 403; html: string }
    | { status: 200; html: string; create: true };

async function memberGate(viewerUserId: string): Promise<MemberGate> {
    const stashed = peekSiteMembership();
    // Reuse the middleware's lookup only for the same user and only when it
    // found a membership: a request can create a household after the lookup.
    const viewer =
        stashed && stashed.userId === viewerUserId
            ? stashed
            : await getHouseholdMembership(viewerUserId);
    if (viewer == null) {
        // Whether this person may start a household is the api's call (its
        // sign-up policy), answered in `/me` as `household.create`.
        const signedIn = currentSiteViewer();
        if (signedIn && viewerMay(signedIn, "household.create")) {
            return {
                status: 200,
                html: createHouseholdFormHtml(),
                create: true,
            };
        }
        return { status: 403, html: forbiddenDashboardHtml() };
    }
    return { status: 200, viewer };
}

export type V2TodayRenderOpts = {
    openEditMealId?: string;
    editError?: string;
    /** A plan move that failed its checks: its edit sheet opens with this. */
    planEdit?: PlanEditDraft;
};

export async function renderDashboardPage(
    c: Context,
    requestedMember: string | undefined,
    error?: string,
    v2LogSheet?: Omit<
        import("./pages/v2/log-sheet.js").RenderLogSheetsOpts,
        "timezone"
    >,
    requestedDate?: string,
    v2Today?: V2TodayRenderOpts,
): Promise<{ status: 200 | 403; html: string }> {
    const viewerUserId: string = c.get("userId");
    const gate = await memberGate(viewerUserId);
    if ("html" in gate) return { status: gate.status, html: gate.html };

    let subject = gate.viewer;
    if (requestedMember && requestedMember !== viewerUserId) {
        const requested = await getHouseholdMembership(requestedMember);
        if (requested == null) {
            return { status: 403, html: notAllowedHtml() };
        }
        subject = requested;
    }
    const access = dashboardAccess(gate.viewer, subject);
    if (!access.ok) {
        return { status: 403, html: notAllowedHtml() };
    }

    const viewerProfile = await getProfile(access.viewer.userId);
    const subjectProfile =
        access.subject.userId === access.viewer.userId
            ? viewerProfile
            : await getProfile(access.subject.userId);
    const members = await listHouseholdMembers(access.viewer.householdId);

    const subjectTz =
        subjectProfile?.timezone && validateTz(subjectProfile.timezone)
            ? subjectProfile.timezone
            : "UTC";

    const calendarToday = todayInTz(subjectTz);
    const selectedDate = parseTodayDateParam(requestedDate, calendarToday);

    const viewMemberId =
        requestedMember && requestedMember !== viewerUserId
            ? requestedMember
            : undefined;

    // Today loads the household's notices itself; the chrome reuses them
    // instead of loading them again.
    const todayView = await loadToday(access.subject, selectedDate, undefined, {
        readOnly: access.subject.userId !== access.viewer.userId,
    });
    const chrome = await viewerChromeWithAttention(
        viewerProfile,
        access.viewer,
        todayView,
    );

    const weighInPrefill = await weighInPrefillForUser(access.viewer.userId);
    const mergedLogSheet =
        v2LogSheet == null
            ? { weighIn: weighInPrefill }
            : {
                  ...v2LogSheet,
                  weighIn: v2LogSheet?.weighIn ?? weighInPrefill,
              };
    const subjectLabel =
        access.subject.userId !== access.viewer.userId
            ? members.find((m) => m.userId === access.subject.userId)
                  ?.displayName
            : undefined;
    // The week plan is the household's, so a peer's read-only day has none.
    const week = subjectLabel ? undefined : await loadTodayWeek(c);
    const plan =
        week && v2Today?.planEdit
            ? (withPlanEditDraft(week, v2Today.planEdit) ?? week)
            : week;
    return {
        status: 200,
        html: renderTodayV2Page({
            chrome: { ...chrome, subjectLabel },
            view: todayView,
            plan,
            today: calendarToday,
            memberQuery: viewMemberId,
            logSheet: mergedLogSheet,
            error,
            openEditMealId: v2Today?.openEditMealId,
            editError: v2Today?.editError,
        }),
    };
}

function openFridgeItemId(
    openModalId: string | undefined,
    openItemId: string | undefined,
    knownItemIds: ReadonlySet<string>,
): string | undefined {
    let raw: string | undefined;
    if (openItemId?.trim()) raw = openItemId.trim();
    else if (openModalId?.startsWith("fridge-edit-")) {
        raw = openModalId.slice("fridge-edit-".length);
    } else if (openModalId?.startsWith("fd-fridge-item-")) {
        raw = openModalId.slice("fd-fridge-item-".length);
    }
    if (!raw) return undefined;
    return knownItemIds.has(raw) ? raw : undefined;
}

function openFridgeAddSheet(
    openModalId: string | undefined,
    openAdd?: boolean,
): boolean {
    if (openAdd) return true;
    return (
        openModalId?.startsWith("fridge-add-food-") === true ||
        openModalId?.startsWith("fridge-add-supply-") === true
    );
}

export async function renderFridgeInventoryPage(
    c: Context,
    error?: string,
    openModalId?: string,
    extras?: {
        didYouMean?: import("./components/did-you-mean.js").DidYouMeanModal;
    },
    opts: { openItemId?: string; openAdd?: boolean } = {},
): Promise<{ status: 200 | 403; html: string }> {
    const base = await kitchenBase(c, KITCHEN_FRIDGE_VIEW, (page) => ({
        today: page.fridge.today,
    }));
    if ("html" in base) return base;
    const { page, notices: noticeResult } = base;
    const snapshot = fridgeOf(page.fridge);
    const today = snapshot.today;
    const allFoods = catalogOf(page.foods).foods;
    const { weights } = scoreSettingsOf(page.score);
    const groceryLines = groceryOf(page.grocery).lines;
    const foodsById = new Map<string, KitchenFridgeFoodMeta>(
        allFoods.map((row) => [
            row.id,
            {
                id: row.id,
                genericFoodId: row.genericFoodId,
                usualAmount: row.usualAmount,
            },
        ]),
    );
    const stocked = new Set(snapshot.items.flatMap((i) => i.foodId ?? []));
    const scores = new Map<string, number>();
    for (const row of allFoods) {
        if (!stocked.has(row.id)) continue;
        const score = foodDisplayScore(row, weights);
        if (score != null) scores.set(row.id, score);
    }
    const knownIds = new Set(snapshot.items.map((row) => row.id));
    const itemId = openFridgeItemId(openModalId, opts.openItemId, knownIds);
    const chromeWithCount = chromeWithKitchenGroceriesCount(
        base.chrome,
        groceryLines,
    );
    return {
        status: 200,
        html: renderKitchenFridgeV2Page({
            locations: snapshot.locations,
            items: snapshot.items,
            today,
            chrome: chromeWithCount,
            error,
            openItemId: itemId,
            openAdd: openFridgeAddSheet(openModalId, opts.openAdd),
            openModalId,
            didYouMean: extras?.didYouMean,
            foodsById,
            // From the recipes the notices already loaded: no extra query.
            useSoonUses: useSoonFor(
                noticeResult.recipesListPrefetch,
                listExpiring(snapshot.items, today, 7),
            ).uses,
            freezeDefaultExpiry: defaultFreezeExpiry(today),
            lowStock: lowStockLevels(noticeResult.notices, allFoods),
            scores,
            usuals: addableUsuals(allFoods),
        }),
    };
}

/** The usuals the Add sheets offer, each with the plain food it belongs to. */
function addableUsualRows(
    foods: readonly Food[],
): { plainId: string; storeId: string | null; add: FridgeAddUsual }[] {
    return usualProductRows({ foods }).rows.map(({ food, usual }) => {
        const amount = food.usualAmount;
        const unit = amount?.unit?.trim() || "each";
        const qty =
            amount?.amount != null && amount.amount > 0 ? amount.amount : 1;
        const label = formatQuantityDisplayParts(qty, unit);
        return {
            plainId: food.id,
            // The store the usual goes to by its own settings: its product's
            // first, as the domain reads them.
            storeId: usual?.usualStoreId ?? food.usualStoreId ?? null,
            add: {
                foodId: (usual ?? food).id,
                kind: (usual ?? food).kind === "supply" ? "supply" : "food",
                name: food.name,
                subtitle: usual ? `${usual.name} · ${label}` : label,
                amount: qty,
                unit,
            },
        };
    });
}

/** The usuals the fridge's Add sheet offers: each as its usual product, with its usual amount. */
function addableUsuals(foods: readonly Food[]): FridgeAddUsual[] {
    return addableUsualRows(foods).map((row) => row.add);
}

/**
 * The usuals the grocery Add sheet offers: those not on the list yet, the ones
 * running low first, each with the level it is below.
 */
function groceryAddUsuals(
    foods: readonly Food[],
    lines: readonly import("../domain/grocery.js").GroceryLine[],
    low: {
        below: ReadonlyMap<string, string>;
        left: ReadonlyMap<string, string>;
    },
    storeNames: ReadonlyMap<string, string>,
): GroceryAddUsual[] {
    const onList = new Set(
        lines.flatMap((line) => (line.foodId ? [line.foodId] : [])),
    );
    const plainById = new Map(foods.map((food) => [food.id, food]));
    return addableUsualRows(foods)
        .filter(
            (row) => !onList.has(row.plainId) && !onList.has(row.add.foodId),
        )
        .map((row): GroceryAddUsual => {
            const below = low.below.get(row.plainId);
            const left = low.left.get(row.plainId);
            const storeName =
                row.storeId != null ? storeNames.get(row.storeId) : undefined;
            // The schedule lives on the plain food, already loaded with it.
            const plain = plainById.get(row.plainId);
            const cadence =
                plain && !plain.restockPaused
                    ? usualScheduleLabel({
                          schedule: plain.restockSchedule,
                          everyWeeks: plain.restockEveryWeeks,
                      })
                    : null;
            return {
                ...row.add,
                ...(below != null ? { lowBelow: below } : {}),
                ...(below != null && left != null ? { lowLeft: left } : {}),
                ...(storeName != null ? { storeName } : {}),
                ...(cadence != null ? { cadence: cadence.toLowerCase() } : {}),
            };
        })
        .sort(
            (a, b) =>
                Number(b.lowBelow != null) - Number(a.lowBelow != null) ||
                a.name.localeCompare(b.name),
        );
}

function chromeWithKitchenGroceriesCount<
    T extends import("./attention.js").AppChromeBase,
>(chrome: T, lines: import("../domain/grocery.js").GroceryLine[]): T {
    return {
        ...chrome,
        v2KitchenGroceriesCount: groceryOpenLineCount(lines),
    };
}

function kitchenGroceryLineMeta(
    line: GroceryLineView,
    ctx: {
        allFoods: Food[];
        catalog: Awaited<ReturnType<typeof effectiveFoodsByIds>>;
        memberAllergens: import("../domain/grocery.js").GroceryAllergenMember[];
        storeName: string;
        sectionName: string;
        /** The viewer's score weights: the badge on the line uses them. */
        scoreWeights: ScoreWeights;
    },
): KitchenGroceriesLineMeta {
    const foodRow = line.foodId
        ? ctx.allFoods.find((row) => row.id === line.foodId)
        : null;
    const eff = line.foodId ? ctx.catalog.get(line.foodId) : null;
    const genericFood = foodRow?.genericFoodId
        ? ctx.allFoods.find((row) => row.id === foodRow.genericFoodId)
        : foodRow;
    const usualProductId = genericFood?.usualProductId ?? null;
    const isUsual = isUsualGroceryLine({
        lineFoodId: line.foodId,
        effectiveProductId: eff?.product?.id,
        food: foodRow,
        genericOf: (id) => ctx.allFoods.find((row) => row.id === id),
    });
    let plainFoodName: string | null = null;
    if (genericFood && foodRow?.genericFoodId) {
        plainFoodName = genericFood.name;
    } else if (
        genericFood &&
        usualProductId &&
        line.foodId === genericFood.id
    ) {
        plainFoodName = genericFood.name;
    }
    const warning = groceryAllergenWarning(
        line.displayName,
        ctx.memberAllergens,
        eff?.allergens ?? null,
    );
    const productScore = foodRow
        ? foodDisplayScore(foodRow, ctx.scoreWeights)
        : null;
    return {
        plainFoodName,
        isUsual,
        allergenWarning: warning?.text ?? null,
        storeName: ctx.storeName,
        sectionName: ctx.sectionName,
        productScore,
    };
}

export async function renderGroceryListPage(
    c: Context,
    opts: {
        error?: string;
        allergenNotices?: Notice[];
        allergenRetry?: GroceryAllergenRetry;
        didYouMean?: import("./components/did-you-mean.js").DidYouMeanModal;
        openModalId?: string;
        openLineId?: string;
        openPutAway?: boolean;
        putAwayDraft?: PutAwayDraft;
        /** The stores to show (a store id, or several); none shows every store. */
        storeFilter?: string | readonly string[];
    } = {},
): Promise<{ status: 200 | 403; html: string }> {
    const base = await kitchenBase(c, KITCHEN_GROCERIES_VIEW, (page) => ({
        today: page.fridge.today,
    }));
    if ("html" in base) return base;
    const { page, notices: noticeResult, chrome } = base;
    const householdId = base.member.householdId;
    const snapshot = groceryOf(page.grocery);
    const fridge = fridgeOf(page.fridge);
    const memberAllergens = allergenMembersOf(page.rules, householdId);
    const rulesByStore = new Map(
        snapshot.stores.map((store) => [
            store.id,
            storeRulesOf(page.rules, householdId, store.id),
        ]),
    );
    const foodCatalog = catalogOf(page.foods);
    const allFoods = foodCatalog.foods;
    const productsByPlain = new Map<string, Food[]>();
    for (const row of allFoods) {
        if (!row.genericFoodId || row.archivedAt) continue;
        const list = productsByPlain.get(row.genericFoodId) ?? [];
        list.push(row);
        productsByPlain.set(row.genericFoodId, list);
    }
    const catalog = effectiveFoodsOf(foodCatalog, [
        ...snapshot.lines.map((line) => line.foodId),
        ...fridge.items.map((item) => item.foodId),
    ]);
    const today = fridge.today;
    const dismissed = new Set(page.dismissals.keys);
    const restockByLine = new Map<string, Notice[]>();
    for (const notice of groceryRestockNotices(
        snapshot.lines,
        fridge.items,
        today,
    )) {
        if (isDismissedIn(notice, dismissed)) continue;
        restockByLine.set(notice.subject.id, [notice]);
    }
    const stores = snapshot.stores.map((store) => {
        const storeLines = snapshot.lines.filter(
            (line) => line.storeId === store.id,
        );
        const sections = snapshot.sections
            .filter(
                (section) =>
                    section.storeId === store.id &&
                    (!section.hidden ||
                        storeLines.some(
                            (line) => line.sectionId === section.id,
                        )),
            )
            .map((section) => ({
                ...section,
                lines: storeLines
                    .filter((line) => line.sectionId === section.id)
                    .map((line) => {
                        const effective = line.foodId
                            ? catalog.get(line.foodId)
                            : null;
                        const products = line.foodId
                            ? (productsByPlain.get(line.foodId) ?? [])
                            : [];
                        const plain = line.foodId
                            ? allFoods.find((row) => row.id === line.foodId)
                            : null;
                        const usualId = plain?.usualProductId ?? null;
                        const putAwayProducts =
                            products.length > 0 && plain
                                ? [
                                      {
                                          id: plain.id,
                                          label: plain.name,
                                      },
                                      ...products.map((product) => ({
                                          id: product.id,
                                          label: product.brand
                                              ? `${product.name} · ${product.brand}`
                                              : product.name,
                                      })),
                                  ]
                                : null;
                        return {
                            ...line,
                            notices: restockByLine.get(line.id) ?? [],
                            alreadyHave: alreadyHaveTag(
                                line,
                                fridge.items,
                                catalog,
                            ),
                            lastLocationId:
                                fridge.items
                                    .filter(
                                        (item) =>
                                            item.foodId &&
                                            item.foodId === line.foodId,
                                    )
                                    .at(-1)?.locationId ??
                                fridge.locations[0]?.id ??
                                null,
                            usualProductName: effective?.product?.name ?? null,
                            usualPickerHref: line.foodId
                                ? usualProductsPickerHref(
                                      plainFoodIdForUsualPicker(
                                          line.foodId,
                                          allFoods.find(
                                              (row) => row.id === line.foodId,
                                          ),
                                      ),
                                      "/kitchen/groceries",
                                  )
                                : null,
                            putAwayProducts,
                            putAwayProductId: usualId ?? plain?.id ?? null,
                        };
                    }),
            }));
        return {
            ...store,
            sections,
            rules: rulesByStore.get(store.id) ?? [],
        };
    });
    const unknownAllergen = snapshot.lines.some((line) => {
        const food = line.foodId ? catalog.get(line.foodId) : null;
        return (
            matchGroceryAllergens(
                line.displayName,
                memberAllergens,
                food ? food.allergens : null,
            ) === "unknown"
        );
    });
    const locations = fridge.locations.map((loc) => ({
        id: loc.id,
        name: loc.name,
    }));
    const storeIds = new Set(stores.map((row) => row.id));
    const sectionNameById = new Map(
        stores.flatMap((store) =>
            store.sections.map((section) => [section.id, section.name]),
        ),
    );
    const storeNameById = new Map(
        stores.map((store) => [store.id, store.name]),
    );
    const { weights: scoreWeights } = scoreSettingsOf(page.score);
    const metaCtx = {
        allFoods,
        catalog,
        memberAllergens,
        scoreWeights,
    };
    const lineMeta = new Map<string, KitchenGroceriesLineMeta>();
    const enrich = (line: GroceryLineView): GroceryLineView => {
        const name = kitchenGroceryLineMeta(line, {
            ...metaCtx,
            storeName: storeNameById.get(line.storeId) ?? "No store",
            sectionName: sectionNameById.get(line.sectionId) ?? "Other",
        });
        lineMeta.set(line.id, name);
        return line;
    };
    for (const store of stores) {
        for (const section of store.sections) {
            section.lines = section.lines.map(enrich) as typeof section.lines;
        }
    }
    const orphanRaw = snapshot.lines.filter(
        (line) => !storeIds.has(line.storeId),
    );
    const noStoreLines: GroceryLineView[] = orphanRaw.map((line) => {
        const effective = line.foodId ? catalog.get(line.foodId) : null;
        const products = line.foodId
            ? (productsByPlain.get(line.foodId) ?? [])
            : [];
        const plain = line.foodId
            ? allFoods.find((row) => row.id === line.foodId)
            : null;
        const usualId = plain?.usualProductId ?? null;
        return enrich({
            ...line,
            notices: restockByLine.get(line.id) ?? [],
            alreadyHave: alreadyHaveTag(line, fridge.items, catalog),
            lastLocationId:
                fridge.items
                    .filter(
                        (item) => item.foodId && item.foodId === line.foodId,
                    )
                    .at(-1)?.locationId ??
                fridge.locations[0]?.id ??
                null,
            usualProductName: effective?.product?.name ?? null,
            usualPickerHref: null,
            putAwayProducts: null,
            putAwayProductId: usualId ?? plain?.id ?? null,
        });
    });
    const checkedLines: GroceryLineView[] = snapshot.lines
        .filter((line) => line.checked)
        .map((line) => {
            const inStore = stores
                .flatMap((s) => s.sections)
                .flatMap((s) => s.lines)
                .find((row) => row.id === line.id);
            if (inStore) return inStore;
            return (
                noStoreLines.find((row) => row.id === line.id) ??
                enrich({
                    ...line,
                    notices: restockByLine.get(line.id) ?? [],
                    alreadyHave: alreadyHaveTag(line, fridge.items, catalog),
                    lastLocationId:
                        fridge.items
                            .filter(
                                (item) =>
                                    item.foodId && item.foodId === line.foodId,
                            )
                            .at(-1)?.locationId ??
                        fridge.locations[0]?.id ??
                        null,
                    usualProductName: line.foodId
                        ? (catalog.get(line.foodId)?.product?.name ?? null)
                        : null,
                    usualPickerHref: null,
                    putAwayProducts: null,
                    putAwayProductId: null,
                })
            );
        });
    const asked =
        typeof opts.storeFilter === "string"
            ? [opts.storeFilter]
            : (opts.storeFilter ?? []);
    const selectedStoreIds = stores
        .map((store) => store.id)
        .filter((id) => asked.includes(id));
    const chromeWithCount = chromeWithKitchenGroceriesCount(
        chrome,
        snapshot.lines,
    );
    const addStoreId = addStoreIdFromModal(opts.openModalId);
    const lowLeft = new Map<string, string>();
    for (const notice of noticeResult.notices) {
        if (notice.code !== "grocery.running_low") continue;
        const left = lowLeftFromReason(notice.params.reason);
        if (left != null) lowLeft.set(notice.subject.id, left);
    }
    return {
        status: 200,
        html: renderKitchenGroceriesV2Page({
            chrome: chromeWithCount,
            stores,
            noStoreLines,
            checkedLines,
            locations,
            lineMeta,
            openLineCount: groceryOpenLineCount(snapshot.lines),
            selectedStoreIds,
            error: opts.error,
            unknownAllergen: unknownAllergen && !opts.allergenNotices?.length,
            openLineId: opts.openLineId,
            openPutAway: opts.openPutAway,
            putAwayDraft: opts.putAwayDraft,
            openAdd: isGroceryAddModal(opts.openModalId),
            shareEnabled: chrome.flags.mcpShareLinks,
            openShare: opts.openModalId === GROCERY_SHARE_SHEET_ID,
            addStoreId,
            usuals: groceryAddUsuals(
                allFoods,
                snapshot.lines,
                {
                    below: lowStockLevels(noticeResult.notices, allFoods),
                    left: lowLeft,
                },
                new Map(snapshot.stores.map((store) => [store.id, store.name])),
            ),
            allergenNotices: opts.allergenNotices,
            allergenRetry: opts.allergenRetry,
            didYouMean: opts.didYouMean,
        }),
    };
}

export async function renderSettingsSavedV2Route(
    c: Context,
    opts: {
        error?: string;
        openModalId?: string;
        typed?: Record<string, string | string[]>;
        q?: string;
    } = {},
): Promise<{ status: 200 | 403; html: string }> {
    const base = await kitchenBase(c, SETTINGS_SAVED_VIEW);
    if ("html" in base) return base;
    const householdId = base.member.householdId;
    const catalog = catalogOf(base.page.foods);
    const aliasMap = catalog.aliases;
    const withAliases = catalog.foods.map((food) => ({
        ...food,
        aliases: aliasMap.get(food.id) ?? [],
    }));
    const q = opts.q?.trim() ?? "";
    let filteredFoods = withAliases;
    let recipes = await listRecipes(
        recipesReader(recipeSetOf(base.page.recipes)),
        householdId,
    );
    if (q) {
        const searchable = withAliases.filter((f) => !f.archivedAt);
        const matched = matchFoodsByWords(q, searchable, aliasMap);
        const keepIds = new Set<string>();
        for (const food of matched) {
            keepIds.add(food.id);
            if (food.genericFoodId) keepIds.add(food.genericFoodId);
        }
        for (const food of searchable) {
            if (food.genericFoodId && keepIds.has(food.genericFoodId)) {
                keepIds.add(food.id);
            }
        }
        filteredFoods = withAliases.filter((f) => keepIds.has(f.id));
        const lower = q.toLowerCase();
        recipes = recipes.filter((r) => r.name.toLowerCase().includes(lower));
    }
    return {
        status: 200,
        html: renderSettingsSavedV2Page({
            chrome: base.chrome,
            foods: filteredFoods,
            recipes,
            duplicateCount: base.notices.possibleDuplicatePairs.length,
            searchQuery: q,
            error: opts.error,
            openModalId: opts.openModalId,
            typed: opts.typed,
        }),
    };
}

export async function renderSettingsScoreV2Route(
    viewerUserId: string,
    opts: { error?: string; draft?: ScoreFormDraft } = {},
): Promise<{ status: 200 | 403; html: string }> {
    const gate = await memberGate(viewerUserId);
    if ("html" in gate) return { status: gate.status, html: gate.html };
    const householdId = gate.viewer.householdId;
    const profile = await getProfile(viewerUserId);
    const chrome = await viewerChromeWithAttention(profile, gate.viewer);
    const [settings, allergens] = await Promise.all([
        scoreSettingsForViewer(
            liveScoreSettingsStore(),
            householdId,
            viewerUserId,
        ),
        liveRulesStore().listAllergens(householdId, viewerUserId),
    ]);
    const householdPreset = isUsableChoice(settings.householdDefault)
        ? settings.householdDefault.preset
        : DEFAULT_SCORE_PRESET;
    return {
        status: 200,
        html: renderSettingsScoreV2Page({
            chrome,
            preset: settings.preset,
            weights: settings.weights,
            followsHousehold: settings.member == null,
            householdPresetLabel: SCORE_PRESET_LABELS[householdPreset],
            canEditHousehold: canManageHousehold(gate.viewer),
            warnTraces: settings.warnTraces,
            compareGoals: settings.compareGoals,
            allergensText:
                allergens.length > 0
                    ? allergens
                          .map((row) => ALLERGEN_LABELS[row.allergen])
                          .join(", ")
                    : "None set",
            allergensHref: `/settings/household/members/${viewerUserId}`,
            error: opts.error,
            draft: opts.draft,
        }),
    };
}

export async function renderSettingsScoreHouseholdV2Route(
    viewerUserId: string,
    opts: { error?: string; draft?: ScoreFormDraft } = {},
): Promise<{ status: 200 | 403; html: string }> {
    const gate = await memberGate(viewerUserId);
    if ("html" in gate) return { status: gate.status, html: gate.html };
    // Reading the default's editor is for the people who may change it.
    if (!canManageHousehold(gate.viewer)) {
        return { status: 403, html: notAllowedHtml() };
    }
    const profile = await getProfile(viewerUserId);
    const chrome = await viewerChromeWithAttention(profile, gate.viewer);
    // The default alone: the viewer's own choice must not stand in for it.
    const settings = await scoreSettingsForHousehold(
        liveScoreSettingsStore(),
        gate.viewer.householdId,
    );
    const current = settings.householdDefault;
    const usable = isUsableChoice(current);
    return {
        status: 200,
        html: renderSettingsScoreHouseholdV2Page({
            chrome,
            preset: usable ? current.preset : DEFAULT_SCORE_PRESET,
            weights: settings.weights,
            isSet: usable,
            error: opts.error,
            draft: opts.draft,
        }),
    };
}

/** What the Add a usual sheet should show: set by its routes, built into a view here. */
export type UsualAddRequest = {
    tab?: UsualAddTab;
    /** A search of foods (the Search tab). */
    search?: string;
    scan?:
        | ({ kind: "found" } & UsualAddFound)
        | {
              kind: "miss";
              code: string;
              lookupFailed: boolean;
              paused?: boolean;
          }
        | { kind: "invalid"; code: string };
    type?: { values: Record<string, string> };
    error?: { message: string; field: string | null };
};

export async function renderUsualProductsListPage(
    c: Context,
    opts: {
        error?: string;
        from?: string;
        q?: string;
        storeFilter?: string;
        openFoodId?: string;
        openRestock?: boolean;
        add?: UsualAddRequest;
    } = {},
): Promise<{ status: 200 | 403; html: string }> {
    const base = await kitchenBase(c, KITCHEN_USUALS_VIEW);
    if ("html" in base) return base;
    const { page, notices: noticeResult } = base;
    const catalog = catalogOf(page.foods);
    const foods = catalog.foods;
    const { rows, addable } = usualProductRows({
        foods,
        barcodedFoodIds: catalog.barcodedFoodIds,
    });
    const q = (opts.add?.search ?? opts.q)?.trim() ?? "";
    const request = opts.add;
    let add: UsualAddView | undefined;
    if (request || q) {
        const aliases = catalog.aliases;
        add = {
            tab: request?.tab ?? "scan",
            type: request?.type,
            error: request?.error,
        };
        if (q) {
            const matched = matchFoodsByWords(q, addable, aliases);
            add.search = {
                q,
                results: matched.slice(0, 20),
                truncated: matched.length > 20,
            };
            if (!request?.tab) add.tab = "search";
        }
        if (request?.scan?.kind === "found") {
            const found = usualAddFoundView(request.scan, foods, aliases);
            if (found) add.scan = found;
        } else if (request?.scan) {
            add.scan = request.scan;
        }
    }
    const grocery = groceryOf(page.grocery);
    const groceryLines = grocery.lines;
    const chromeWithCount = chromeWithKitchenGroceriesCount(
        base.chrome,
        groceryLines,
    );
    const stores = grocery.stores;
    const storesById = new Map(stores.map((row) => [row.id, row]));
    const foodsById = new Map(
        foods.map((row) => [
            row.id,
            { id: row.id, genericFoodId: row.genericFoodId },
        ]),
    );
    const lowFoodIds = new Set(
        noticeResult.notices
            .filter((notice) => notice.code === "grocery.running_low")
            .map((notice) => notice.subject.id),
    );
    const rowMeta = new Map<string, KitchenUsualsRowMeta>();
    for (const row of rows) {
        rowMeta.set(
            row.food.id,
            kitchenUsualRowMeta(row, {
                storesById,
                groceryLines,
                foodsById,
                lowFoodIds,
            }),
        );
    }
    const selectedStoreIds = parseUsualsStoreFilter(opts.storeFilter, stores);
    const knownOpen =
        opts.openFoodId && rows.some((row) => row.food.id === opts.openFoodId)
            ? opts.openFoodId
            : undefined;
    let error = opts.error;
    if (opts.openFoodId && !knownOpen && !error) {
        error = "Unknown food.";
    }
    return {
        status: 200,
        html: renderKitchenUsualsV2Page({
            chrome: chromeWithCount,
            rows,
            stores,
            rowMeta,
            addable,
            selectedStoreIds,
            error,
            openFoodId: knownOpen,
            openRestock: opts.openRestock,
            restockDay: page.settings.restock_enabled
                ? restockWeekdayLabel(page.settings.restock_weekday)
                : null,
            add,
            openGroceriesCount: groceryOpenLineCount(groceryLines),
        }),
    };
}

/** The owner first, then everyone else in the order given. */
export function ownerFirst<T extends { role: string }>(
    members: readonly T[],
): T[] {
    // oxlint-disable-next-line foodable/no-raw-role-check -- orders the list for display; a data lookup, not a permission decision
    const owners = members.filter((m) => m.role === "owner");
    // oxlint-disable-next-line foodable/no-raw-role-check -- orders the list for display; a data lookup, not a permission decision
    return [...owners, ...members.filter((m) => m.role !== "owner")];
}

/** Settings › Household › Stores, from the stores view. */
export async function renderSettingsStoresV2Route(
    c: Context,
    opts: { error?: string; open?: string; reorder?: boolean } = {},
): Promise<{ status: 200 | 403; html: string }> {
    const base = await kitchenBase(c, SETTINGS_STORES_VIEW);
    if ("html" in base) return base;
    const grocery = groceryOf(base.page.grocery);
    const counts = groceryLineCounts(grocery.lines);
    return {
        status: 200,
        html: renderSettingsStoresV2Page({
            chrome: base.chrome,
            stores: grocery.stores.map((row) => ({
                id: row.id,
                name: row.name,
                sectionCount: grocery.sections.filter(
                    (s) => s.storeId === row.id && !s.hidden,
                ).length,
                lineCount: counts.byStore.get(row.id) ?? 0,
            })),
            defaultStoreId: grocery.preferences.defaultStoreId,
            useUsualStore: grocery.preferences.useUsualStore,
            canManage: viewerMay(base.viewer, "stores.manage"),
            reorder: opts.reorder,
            error: opts.error,
            open: opts.open,
        }),
    };
}

/** One store's page, from the stores view; 404 when the store is not the household's. */
export async function renderSettingsStoreV2Route(
    c: Context,
    storeId: string,
    opts: {
        error?: string;
        open?: string;
        rename?: boolean;
        renameSectionId?: string;
    } = {},
): Promise<{ status: 200 | 403 | 404; html: string }> {
    const base = await kitchenBase(c, SETTINGS_STORES_VIEW);
    if ("html" in base) return base;
    const grocery = groceryOf(base.page.grocery);
    const store = grocery.stores.find((row) => row.id === storeId);
    if (!store) {
        return {
            status: 404,
            html: notFoundHtml("Store"),
        };
    }
    const counts = groceryLineCounts(grocery.lines);
    return {
        status: 200,
        html: renderSettingsStoreV2Page({
            chrome: base.chrome,
            store,
            sections: grocery.sections.filter((s) => s.storeId === store.id),
            sectionLineCounts: counts.bySection,
            lineCount: counts.byStore.get(store.id) ?? 0,
            rules: storeRulesOf(
                base.page.rules,
                base.member.householdId,
                store.id,
            ),
            moveTarget: deleteMoveTarget(
                grocery.stores,
                store.id,
                grocery.preferences.defaultStoreId,
            ),
            canManage: viewerMay(base.viewer, "stores.manage"),
            rename: opts.rename,
            renameSectionId: opts.renameSectionId,
            error: opts.error,
            open: opts.open,
        }),
    };
}

/** What the two Possible duplicates pages read (one view): the pairs nobody kept separate and each food's use count. */
async function loadDuplicatesData(c: Context) {
    const base = await kitchenBase(c, SETTINGS_DUPLICATES_VIEW);
    if ("html" in base) return base;
    const { duplicates } = base.page;
    return {
        chrome: base.chrome,
        refCounts: new Map(Object.entries(duplicates.ref_counts)),
        pairs: duplicates.pairs.map((pair): PossibleDuplicatePair => ({
            subject: foodOf(pair.subject),
            related: foodOf(pair.related),
            rule: pair.rule,
        })),
    };
}

export async function renderSettingsDuplicatesRoute(
    c: Context,
    opts: { error?: string } = {},
): Promise<{ status: 200 | 403; html: string }> {
    const data = await loadDuplicatesData(c);
    if ("html" in data) return data;
    return {
        status: 200,
        html: renderSettingsDuplicatesV2Page({
            chrome: data.chrome,
            pairs: data.pairs,
            refCounts: data.refCounts,
            error: opts.error,
        }),
    };
}

/** The compare page of one pair; 404 when the two foods are not a current suggestion. */
export async function renderSettingsDuplicateCompareRoute(
    c: Context,
    foodA: string,
    foodB: string,
    opts: { error?: string; mergePost?: DuplicateMergePost } = {},
): Promise<{ status: 200 | 403 | 404; html: string }> {
    const data = await loadDuplicatesData(c);
    if ("html" in data) return data;
    const pair = findDuplicatePair(data.pairs, foodA, foodB);
    if (!pair) {
        return {
            status: 404,
            html: notFoundHtml("Pair"),
        };
    }
    return {
        status: 200,
        html: renderSettingsDuplicateCompareV2Page({
            chrome: data.chrome,
            pair,
            refCounts: data.refCounts,
            error: opts.error,
            mergePost: opts.mergePost,
        }),
    };
}
