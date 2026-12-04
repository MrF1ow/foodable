import { Hono, type Context } from "hono";

import {
    listAllRefusalHosts,
    renderHouseholdRestockRoute,
} from "../loaders.js";
import { formText } from "../form.js";
import type { ApiSchemas } from "@foodable/contract";
import {
    ApiCallError,
    firstErrorMessage,
    unwrap,
    unwrapEmpty,
    webApi,
} from "../api.js";
import {
    householdInvitesPage,
    householdMemberPage,
    householdReadersPage,
    householdSettingsPage,
    householdTimezonePage,
    householdTokenPage,
} from "../household-api.js";
import { isAllergenCode } from "../../domain/rules.js";
import {
    USUAL_GRAMS_PER_EACH_FIELD,
    USUAL_GRAMS_PER_ML_FIELD,
    USUAL_WEIGHTS_MARKER,
    USUAL_WHEN_LOW_FIELD,
    USUAL_WHEN_LOW_MARKER,
} from "../pages/v2/kitchen-usuals.js";
import {
    requireAction,
    requireManager,
    requireMember,
    requireOwner,
    requireSiteUser,
    siteMember,
} from "../middleware.js";
import {
    SETTINGS_HOUSEHOLD_VIEW,
    SETTINGS_INVITES_VIEW,
    SETTINGS_VIEW,
    viewFirst,
} from "../views-api.js";
import {
    parseMemberInput,
    mergeHouseholdConfig,
    parseHouseholdConfigPatch,
    parseHouseholdSettingsForm,
} from "../../household.js";
import { can } from "../../domain/permissions.js";
import { createGroceryStore } from "../../domain/settings.js";
import { updateHouseholdConfigLocked } from "../../db/household.js";
import { liveNotifier } from "../../db/notify.js";
import { liveSettingsStore } from "../../db/settings.js";
import {
    liveFoodsStore,
    mergeLiveFoodPair,
    mergeLiveFoods,
} from "../../db/foods.js";
import { liveFridgeStore } from "../../db/fridge.js";
import { liveRecipesStore } from "../../db/recipes.js";
import { liveNoticeDismissalsStore } from "../../db/notice-dismissals.js";
import { liveGroceryStore } from "../../db/grocery.js";
import { householdToday } from "../../db/restock.js";
import {
    buildFoodUpdate,
    addProduct,
    createProduct,
    findFoodById,
    findOrCreateFoodByBarcode,
    FoodsInputError,
    MERGE_PAIR_PICK_FIELDS,
    type MergePairPickField,
    linkProduct,
    parseUsualPurchase,
    removeProduct,
    setUsualProduct,
    setUsualSchedule,
    updateFood,
} from "../../domain/foods.js";
import { fridgeBarcodeLookup } from "./fridge.js";
import {
    renderUsualProductsListPage,
    renderSettingsDuplicateCompareRoute,
    renderSettingsDuplicatesRoute,
    renderSettingsSavedV2Route,
} from "../loaders.js";
import {
    dismissNotice,
    type NoticesForDeps,
} from "../../domain/notices-for.js";
import { NoticeDismissError } from "../../domain/notice-dismissals.js";
import {
    safeReturnPath,
    usualProductsPickerHref,
} from "../usual-products-path.js";
import { HOUSEHOLD_ADD_MEMBER_SHEET_ID } from "../pages/v2/settings-household-add-member.js";
import {
    HOUSEHOLD_LOCATION_SHEET_ID,
    HOUSEHOLD_NAME_SHEET_ID,
} from "../pages/v2/settings-household.js";
import { RESTOCK_PATH } from "../pages/v2/settings-restock.js";
import { READERS_PATH } from "../pages/v2/settings-readers.js";
import type { SocialReaderId } from "../../copy/social-readers.js";
import { FOODS_MERGE_MODAL_ID } from "../pages/v2/settings-saved.js";
import {
    DUPLICATES_PATH,
    DUPLICATES_VIEW_COMPARE,
    duplicatesBackFrom,
    type DuplicateMergePost,
} from "../pages/v2/settings-duplicates.js";
import {
    normalizeMemoryHost,
    type FetchMemoryStore,
} from "../../domain/fetch-memory.js";
import { recipeFetchMemory } from "../../db/fetch-memory.js";
import { householdPlacesRoutes } from "./household-places.js";
import { householdStoresRoutes } from "./household-stores.js";
import { isInviteId } from "../../db/invites.js";
import { notFoundHtml } from "../gates.js";
import { settingsBackHref } from "../settings-back.js";
import { getBaseUrl } from "../../url.js";

// TOAST_KEYS: "household.fetch-refusal.cleared", "household.fetch-refusals.cleared-all", "household.restock.saved", "household.timezone.saved"

import { usualAddRoutes } from "./usual-add.js";

export const householdRoutes = new Hono();
householdRoutes.route("/", usualAddRoutes);

// Settings › Household › Stores in the new app (own file: ten routes of its own).
householdRoutes.route("/", householdStoresRoutes);
householdRoutes.route("/", householdPlacesRoutes);

/** What the api or a form check refused, as the sentence the page shows. */
function refusalMessage(err: unknown, fallback: string): string {
    if (err instanceof ApiCallError) {
        return err.detail ?? firstErrorMessage(err) ?? fallback;
    }
    return err instanceof Error ? err.message : fallback;
}

/** An api refusal a form shows in place; anything else (a 5xx) is rethrown. */
function shownRefusal(err: unknown): boolean {
    return (
        !(err instanceof ApiCallError) ||
        (err.status >= 400 && err.status < 500 && err.status !== 401)
    );
}

async function householdFormError(
    c: Context,
    err: unknown,
    openModalId?: string,
) {
    if (!shownRefusal(err)) throw err;
    const message = refusalMessage(err, "Could not update household settings.");
    const page = await householdSettingsPage(c, {
        error: message,
        openModalId,
    });
    return { html: page.html, status: 400 as const };
}

/**
 * A refused member action (role, ownership, removal) shows its reason on that
 * person's page, where the menu is. When that page cannot be drawn (they are
 * not in this household), the reason shows on the Household page instead.
 */
async function memberActionError(c: Context, targetId: string, err: unknown) {
    if (!shownRefusal(err)) throw err;
    const message = refusalMessage(err, "Could not update that member.");
    const member = await householdMemberPage(c, targetId, { error: message });
    if (member.status === 200) {
        return { html: member.html, status: 400 as const };
    }
    const page = await householdSettingsPage(c, { error: message });
    return { html: page.html, status: 400 as const };
}

/**
 * A member action aimed at an id that is no uuid names nobody: the plain Not
 * found gate, as the member's own page answers it (767f9128 answered a 500,
 * and the api's 422 would show its validation text).
 */
function noSuchMember(c: Context, targetId: string): Response | null {
    return UUID.test(targetId) ? null : c.html(notFoundHtml(), 404);
}

householdRoutes.get(
    "/settings/household",
    viewFirst(SETTINGS_HOUSEHOLD_VIEW),
    requireSiteUser,
    async (c) => {
        const page = await householdSettingsPage(c);
        return c.html(page.html, page.status);
    },
);

householdRoutes.get(
    "/settings/household/members/:userId",
    viewFirst(SETTINGS_VIEW),
    requireSiteUser,
    async (c) => {
        const page = await householdMemberPage(c, c.req.param("userId"));
        return c.html(page.html, page.status);
    },
);

async function readersFormError(
    c: Context,
    message: string,
    confirmReader?: SocialReaderId,
) {
    const page = await householdReadersPage(c, {
        error: message,
        confirmReader,
    });
    return { html: page.html, status: 400 as const };
}

/** The form fields an owner/admin settings post carries, by name. */
function householdFormFields(
    body: Record<string, unknown>,
    keys: readonly string[],
): Record<string, string | undefined> {
    const out: Record<string, string | undefined> = {};
    for (const key of keys) {
        if (key in body) out[key] = formText(body as never, key);
    }
    return out;
}

/** Parses a household settings form and saves it over the current config. */
async function saveHouseholdSettingsForm(
    householdId: string,
    body: Record<string, unknown>,
    keys: readonly string[],
): Promise<{ ok: true } | { ok: false; error: string }> {
    const patch = parseHouseholdConfigPatch(
        parseHouseholdSettingsForm(householdFormFields(body, keys)),
    );
    if (!patch.ok) return patch;
    await updateHouseholdConfigLocked(householdId, (config) =>
        mergeHouseholdConfig(config, patch.value),
    );
    return { ok: true };
}

householdRoutes.get(
    "/settings/household/restock",
    requireSiteUser,
    async (c) => {
        const page = await renderHouseholdRestockRoute(c.get("userId"));
        return c.html(page.html, page.status);
    },
);

householdRoutes.post(
    "/settings/household/restock",
    requireManager,
    async (c) => {
        const manager = siteMember(c);
        const body = await c.req.parseBody();
        const saved = await saveHouseholdSettingsForm(
            manager.householdId,
            body,
            ["restock_enabled", "restock_weekday", "restock_time"],
        );
        if (!saved.ok) {
            const page = await renderHouseholdRestockRoute(c.get("userId"), {
                error: saved.error,
            });
            return c.html(page.html, 400);
        }
        // toast: none
        return c.redirect(RESTOCK_PATH, 303);
    },
);

householdRoutes.get(
    "/settings/household/readers",
    viewFirst(SETTINGS_VIEW),
    requireSiteUser,
    async (c) => {
        // `?turn_on=<reader>` opens that reader's terms in place.
        const turnOn = c.req.query("turn_on");
        const page = await householdReadersPage(c, {
            confirmReader:
                turnOn === "tiktok" || turnOn === "facebook"
                    ? turnOn
                    : undefined,
        });
        return c.html(page.html, page.status);
    },
);

// The household's time zone is a page of its own, with a search field
// (`?q=`), for owners and admins.
householdRoutes.get(
    "/settings/household/timezone",
    viewFirst(SETTINGS_VIEW),
    requireManager,
    async (c) => {
        const page = await householdTimezonePage(c, { q: c.req.query("q") });
        return c.html(page.html, page.status);
    },
);

householdRoutes.post(
    "/settings/household/timezone",
    requireManager,
    async (c) => {
        const body = await c.req.parseBody();
        const patch = parseHouseholdConfigPatch(
            parseHouseholdSettingsForm(householdFormFields(body, ["timezone"])),
        );
        if (!patch.ok) {
            const page = await householdTimezonePage(c, { error: patch.error });
            return c.html(page.html, page.status === 200 ? 400 : page.status);
        }
        // A post without the field leaves the zone as it was (767f9128's
        // `mergeHouseholdConfig` kept an undefined field); an empty value
        // clears it.
        const timezone = patch.value.preferences?.timezone;
        try {
            await unwrap(
                webApi(c).PATCH("/api/v1/household/settings", {
                    body: timezone === undefined ? {} : { timezone },
                }),
            );
        } catch (err) {
            if (!(err instanceof ApiCallError && err.status === 422)) throw err;
            const page = await householdTimezonePage(c, {
                error: refusalMessage(err, "Choose a time zone from the list."),
            });
            return c.html(page.html, page.status === 200 ? 400 : page.status);
        }
        // toast: none
        return c.redirect("/settings/household", 303);
    },
);

// Clears blocked links: one host when `host` is posted, otherwise every one
// the household has.
householdRoutes.post(
    "/settings/household/fetch-refusals/clear",
    requireManager,
    async (c) => {
        const member = siteMember(c);
        const body = await c.req.parseBody();
        const hostRaw = formText(body, "host").trim();
        const memory: FetchMemoryStore = recipeFetchMemory();
        if (hostRaw === "") {
            const hosts = await listAllRefusalHosts(memory, member.householdId);
            for (const host of hosts) {
                await memory.clearRefusal(member.householdId, host);
            }
            // toast: none
            return c.redirect(READERS_PATH, 303);
        }
        const host = normalizeMemoryHost(hostRaw);
        if (!host) {
            const page = await readersFormError(c, "Enter a valid host.");
            return c.html(page.html, page.status);
        }
        await memory.clearRefusal(member.householdId, host);
        // toast: none
        return c.redirect(READERS_PATH, 303);
    },
);

householdRoutes.get("/settings/household/items", requireSiteUser, (c) => {
    const q = c.req.query("q");
    const target = q
        ? `/settings/saved?q=${encodeURIComponent(q)}`
        : "/settings/saved";
    // toast: none
    return c.redirect(target, 302);
});

householdRoutes.get("/kitchen/usuals", requireSiteUser, async (c) => {
    const page = await renderUsualProductsListPage(c.get("userId"), {
        from: c.req.query("from"),
        q: c.req.query("q"),
        storeFilter: c.req.query("store"),
        openFoodId: c.req.query("food"),
    });
    return c.html(page.html, page.status);
});

householdRoutes.get("/kitchen/usuals/:foodId", requireSiteUser, (c) => {
    const from = c.req.query("from");
    const qs = new URLSearchParams({ food: c.req.param("foodId") });
    if (from) qs.set("from", from);
    return c.redirect(`/kitchen/usuals?${qs.toString()}`, 302);
});

async function usualPickerFormError(
    userId: string,
    foodId: string,
    err: unknown,
    from?: string,
    returnTo?: string,
) {
    const message =
        err instanceof FoodsInputError
            ? err.message
            : err instanceof Error
              ? err.message
              : "Could not update the usual product.";
    const page = await renderUsualProductsListPage(userId, {
        error: message,
        openFoodId: foodId,
        from: safeReturnPath(returnTo ?? from, "/kitchen/usuals"),
        // Keep the store chip the user was on.
        storeFilter:
            new URL(
                safeReturnPath(returnTo ?? from, "/kitchen/usuals"),
                "http://local",
            ).searchParams.get("store") ?? undefined,
    });
    return { html: page.html, status: 400 as const };
}

householdRoutes.post("/kitchen/usuals/:foodId", requireMember, async (c) => {
    const userId = c.get("userId");
    const member = siteMember(c);
    const foodId = c.req.param("foodId");
    const body = await c.req.parseBody();
    const from = formText(body, "from");
    const returnTo = formText(body, "return_to");
    const productRaw = formText(body, "product_food_id");
    const productId = productRaw.trim() === "" ? null : productRaw.trim();
    const usualAmountRaw = formText(body, "usual_amount").trim();
    const usualUnitRaw = formText(body, "usual_unit").trim();
    const usualStoreRaw = formText(body, "usual_store_id").trim();
    const purchase = {
        usualStoreId: usualStoreRaw === "" ? null : usualStoreRaw,
        usualAmount:
            usualAmountRaw === "" && usualUnitRaw === ""
                ? null
                : {
                      amount:
                          usualAmountRaw === "" ? null : Number(usualAmountRaw),
                      unit: usualUnitRaw === "" ? null : usualUnitRaw,
                  },
    };
    try {
        await setUsualProduct(
            liveFoodsStore(),
            member.householdId,
            foodId,
            productId,
            {
                purchase,
                stores: liveSettingsStore(),
                notify: liveNotifier(member.householdId, userId),
            },
        );
        // The new edit sheet posts "Add when it runs low" with the rest. An
        // unchecked box posts nothing, so only the marker says it was on the
        // form: a post without it (the old app) leaves the setting alone.
        if (formText(body, USUAL_WHEN_LOW_MARKER) === "1") {
            await setUsualSchedule(
                liveFoodsStore(),
                member.householdId,
                foodId,
                {
                    restockWhenLow:
                        formText(body, USUAL_WHEN_LOW_FIELD) === "1",
                },
            );
        }
        // The sheet's weight fields: grams per ml and grams per item on the
        // plain food, which recipes read for cups, spoons and counts. A blank
        // field clears that factor; only a post that carries the marker
        // touches them.
        if (formText(body, USUAL_WEIGHTS_MARKER) === "1") {
            await updateFood(liveFoodsStore(), member.householdId, foodId, {
                gramsPerMl: formOptionalNutrient(
                    body,
                    USUAL_GRAMS_PER_ML_FIELD,
                ),
                gramsPerEach: formOptionalNutrient(
                    body,
                    USUAL_GRAMS_PER_EACH_FIELD,
                ),
            });
        }
    } catch (err) {
        const page = await usualPickerFormError(
            userId,
            foodId,
            err,
            from,
            returnTo,
        );
        return c.html(page.html, page.status);
    }
    // toast: none (return path after pick)
    return c.redirect(safeReturnPath(returnTo || from, "/kitchen/usuals"), 303);
});

householdRoutes.post(
    "/kitchen/usuals/:foodId/pick",
    requireMember,
    async (c) => {
        const userId = c.get("userId");
        const member = siteMember(c);
        const foodId = c.req.param("foodId");
        const body = await c.req.parseBody();
        const from = formText(body, "from");
        const store = liveFoodsStore();
        try {
            const pickedId = formText(body, "food_id");
            const picked = pickedId
                ? await findFoodById(store, member.householdId, pickedId)
                : formText(body, "barcode")
                  ? await findOrCreateFoodByBarcode(
                        store,
                        member.householdId,
                        formText(body, "barcode"),
                        (barcode) =>
                            fridgeBarcodeLookup(barcode, member.householdId),
                    )
                  : null;
            if (!picked) {
                throw new FoodsInputError("Pick a food or scan a barcode.");
            }
            await addProduct(store, member.householdId, foodId, picked.id, {
                notify: liveNotifier(member.householdId, userId),
            });
        } catch (err) {
            const page = await usualPickerFormError(userId, foodId, err, from);
            return c.html(page.html, page.status);
        }
        // toast: none. Back to the list, which now shows the product.
        return c.redirect(usualProductsPickerHref(foodId, from), 303);
    },
);

householdRoutes.post(
    "/kitchen/usuals/:foodId/products",
    requireMember,
    async (c) => {
        const userId = c.get("userId");
        const member = siteMember(c);
        const foodId = c.req.param("foodId");
        const body = await c.req.parseBody({ all: true });
        const asText = body as Record<string, string | File>;
        const from = formText(asText, "from");
        try {
            const store = liveFoodsStore();
            const plain = await findFoodById(store, member.householdId, foodId);
            await createProduct(store, member.householdId, foodId, {
                name: formText(asText, "name"),
                brand: formText(asText, "brand"),
                gramsPerEach: formOptionalNutrient(asText, "grams_per_each"),
                gramsPerMl: formOptionalNutrient(asText, "grams_per_ml"),
                calories: formOptionalNutrient(asText, "calories"),
                proteinG: formOptionalNutrient(asText, "protein_g"),
                carbsG: formOptionalNutrient(asText, "carbs_g"),
                fatG: formOptionalNutrient(asText, "fat_g"),
                fiberG: formOptionalNutrient(asText, "fiber_g"),
                sugarG: formOptionalNutrient(asText, "sugar_g"),
                alcoholG: formOptionalNutrient(asText, "alcohol_g"),
                caffeineMg: formOptionalNutrient(asText, "caffeine_mg"),
                allergens: formAllergens(body),
                // Same rule as addProduct: the first product is usual.
                makeUsual: !plain.usualProductId,
                notify: liveNotifier(member.householdId, userId),
            });
        } catch (err) {
            const page = await usualPickerFormError(userId, foodId, err, from);
            return c.html(page.html, page.status);
        }
        // toast: none. Back to the list, which now shows the product.
        return c.redirect(usualProductsPickerHref(foodId, from), 303);
    },
);

householdRoutes.post(
    "/kitchen/usuals/:foodId/products/:productId/remove",
    requireMember,
    async (c) => {
        const userId = c.get("userId");
        const member = siteMember(c);
        const foodId = c.req.param("foodId");
        const body = await c.req.parseBody();
        const from = formText(body, "from");
        try {
            await removeProduct(
                liveFoodsStore(),
                member.householdId,
                foodId,
                c.req.param("productId"),
            );
        } catch (err) {
            const page = await usualPickerFormError(userId, foodId, err, from);
            return c.html(page.html, page.status);
        }
        // toast: none. The list shows the product is gone.
        return c.redirect(usualProductsPickerHref(foodId, from), 303);
    },
);

householdRoutes.post("/settings/household", requireManager, async (c) => {
    const manager = siteMember(c);
    // A body that is not a form (JSON, text, none, malformed multipart) reads
    // as no fields, so `parseMemberInput` answers 400 with the sheet open
    // instead of the parse failing as a 500.
    let body: Record<string, unknown> = {};
    let allFields: Record<string, unknown> = {};
    try {
        // Hono caches the parsed body, so both reads share one request.
        // Member fields come from the plain read (a repeated field keeps its
        // last value); `all: true` joins repeats into an array.
        body = await c.req.parseBody();
        allFields = await c.req.parseBody({ all: true });
    } catch {
        body = {};
        allFields = {};
    }
    const refuse = async (error: string) => {
        const page = await householdSettingsPage(c, {
            error,
            openModalId: HOUSEHOLD_ADD_MEMBER_SHEET_ID,
        });
        return c.html(page.html, 400);
    };
    // Only the owner chooses a role. A role an admin posts is refused, so a
    // forged form cannot make an admin; the sheet an admin sees has no Role.
    // Every submitted value counts (`role` repeated, or `role[]`), not just
    // the last one: a forged `role=admin&role=` must not read as no role.
    // A file or any other non-string value counts as an invalid role.
    const roles = [allFields.role, allFields["role[]"]]
        .flatMap((value) => (Array.isArray(value) ? value : [value]))
        .filter((value) => value !== undefined)
        .map((value) => (typeof value === "string" ? value.trim() : "x"))
        .filter((value) => value !== "");
    const isOwner = can(manager, "household.owner_only").ok;
    let role: "admin" | "member" | null = null;
    if (roles.length > 0) {
        const chosen = roles[0]!;
        // oxlint-disable-next-line foodable/no-raw-role-check -- validates the submitted form value, not the actor's role
        const valid = chosen === "admin" || chosen === "member";
        if (!isOwner || !valid || roles.some((value) => value !== chosen)) {
            return refuse(
                isOwner
                    ? "Choose admin or member."
                    : "Only the owner can choose a role.",
            );
        }
        role = chosen;
    }
    const fields = {
        display_name: String(body.display_name ?? ""),
        password: String(body.password ?? ""),
        email: String(body.email ?? ""),
        username: String(body.username ?? ""),
        login: String(body.login ?? ""),
    };
    const parsed = parseMemberInput(fields);
    if (!parsed.ok) return refuse(parsed.error);
    // The api adds the login and the member, and sets the role, in one step.
    try {
        await unwrap(
            webApi(c).POST("/api/v1/household/members", {
                body: {
                    display_name: parsed.value.displayName,
                    login:
                        fields.login.trim() ||
                        fields.email.trim() ||
                        fields.username.trim(),
                    password: parsed.value.password,
                    ...(role ? { role } : {}),
                },
            }),
        );
    } catch (err) {
        if (!shownRefusal(err)) throw err;
        return refuse(refusalMessage(err, "Could not add that member."));
    }
    // toast: none
    return c.redirect("/settings/household", 303);
});

/** Saves `patch` on the household; a refusal shows on the Household page. */
async function patchHousehold(
    c: Context,
    patch: ApiSchemas["HouseholdSettingsUpdate"],
    openModalId?: string,
): Promise<Response | null> {
    try {
        await unwrap(
            webApi(c).PATCH("/api/v1/household/settings", { body: patch }),
        );
        return null;
    } catch (err) {
        const page = await householdFormError(c, err, openModalId);
        return c.html(page.html, page.status);
    }
}

householdRoutes.post("/settings/household/name", requireManager, async (c) => {
    const body = await c.req.parseBody();
    const name = formText(body, "name").trim();
    if (!name) {
        const page = await householdSettingsPage(c, {
            error: "Enter a household name.",
            openModalId: HOUSEHOLD_NAME_SHEET_ID,
        });
        return c.html(page.html, 400);
    }
    const refused = await patchHousehold(c, { name }, HOUSEHOLD_NAME_SHEET_ID);
    if (refused) return refused;
    // toast: none
    return c.redirect("/settings/household", 303);
});

householdRoutes.post(
    "/settings/household/social-readers",
    requireAction("household.recipe_link_readers"),
    async (c) => {
        const body = await c.req.parseBody();
        const readerRaw = formText(body, "reader").trim();
        const enabledRaw = formText(body, "enabled").trim();
        const reader =
            readerRaw === "tiktok" || readerRaw === "facebook"
                ? readerRaw
                : null;
        const enabled = enabledRaw === "1";
        if (!reader || (enabledRaw !== "1" && enabledRaw !== "0")) {
            const page = await readersFormError(c, "Unknown reader.");
            return c.html(page.html, page.status);
        }
        if (enabled && formText(body, "confirm").trim() !== "1") {
            const page = await readersFormError(
                c,
                "Confirm you understand the terms before turning this on.",
                reader,
            );
            return c.html(page.html, page.status);
        }
        await unwrap(
            webApi(c).PUT("/api/v1/household/social-readers/{reader}", {
                params: { path: { reader } },
                body: { enabled, confirm: enabled },
            }),
        );
        // toast: none
        return c.redirect(READERS_PATH, 303);
    },
);

householdRoutes.post(
    "/settings/household/plurals-same-food",
    requireMember,
    requireManager,
    async (c) => {
        const body = await c.req.parseBody();
        const enabled = formText(body, "plurals_same_food") === "true";
        const refused = await patchHousehold(c, { plurals_same_food: enabled });
        if (refused) return refused;
        // toast: none
        return c.redirect("/settings/household", 303);
    },
);

householdRoutes.post(
    "/settings/household/location",
    requireManager,
    async (c) => {
        const body = await c.req.parseBody();
        const refused = await patchHousehold(
            c,
            { location: formText(body, "location") },
            HOUSEHOLD_LOCATION_SHEET_ID,
        );
        if (refused) return refused;
        // toast: none
        return c.redirect("/settings/household", 303);
    },
);

// A refresh or Back to the token page asks for it with a GET: the token is not
// kept, so send the person to the Household page.
householdRoutes.get("/settings/household/rotate-token", requireOwner, (c) =>
    c.redirect("/settings/household", 303),
);

householdRoutes.post(
    "/settings/household/rotate-token",
    requireOwner,
    async (c) => {
        const { token } = await unwrap(
            webApi(c).POST("/api/v1/household/tokens"),
        );
        // The token is in this page and nowhere else: never cached.
        c.header("Cache-Control", "no-store");
        const page = await householdTokenPage(c, token);
        return c.html(page.html, page.status);
    },
);

householdRoutes.post(
    "/settings/household/members/:userId/make-owner",
    requireOwner,
    async (c) => {
        const targetId = c.req.param("userId");
        const nobody = noSuchMember(c, targetId);
        if (nobody) return nobody;
        try {
            await unwrap(
                webApi(c).POST(
                    "/api/v1/household/members/{user_id}/make-owner",
                    { params: { path: { user_id: targetId } } },
                ),
            );
        } catch (err) {
            const page = await memberActionError(c, targetId, err);
            return c.html(page.html, page.status);
        }
        // toast: none
        return c.redirect("/settings/household", 303);
    },
);

// Removing a person erases their login, tokens and personal nutrition history
// through the same path as delete_account. Shared household data (fridge,
// grocery, recipes, foods) stays.
householdRoutes.post(
    "/settings/household/members/:userId/remove",
    requireOwner,
    async (c) => {
        const body = await c.req.parseBody();
        const targetId = c.req.param("userId");
        const nobody = noSuchMember(c, targetId);
        if (nobody) return nobody;
        // Who may be removed, and the confirm the sheet asks for, are the api's
        // call, in 767f9128's order: yourself and the owner are refused before
        // an unconfirmed post is asked to confirm.
        try {
            await unwrapEmpty(
                webApi(c).DELETE("/api/v1/household/members/{user_id}", {
                    params: {
                        path: { user_id: targetId },
                        query: { confirm: formText(body, "confirm") === "yes" },
                    },
                }),
            );
        } catch (err) {
            const page = await memberActionError(c, targetId, err);
            return c.html(page.html, page.status);
        }
        // toast: none
        return c.redirect("/settings/household", 303);
    },
);

householdRoutes.post(
    "/settings/household/stores",
    requireManager,
    async (c) => {
        const manager = siteMember(c);
        const body = await c.req.parseBody();
        try {
            await createGroceryStore(
                liveSettingsStore(),
                manager.householdId,
                formText(body, "name"),
            );
        } catch (err) {
            const page = await householdFormError(c, err);
            return c.html(page.html, page.status);
        }
        // toast: none
        return c.redirect("/settings/household", 303);
    },
);

/**
 * Adds or removes a row of a person's allergens, dislikes or rules through the
 * api, which allows that person or an owner or admin. A refusal shows on the
 * Household page with that person's sheet open.
 */
/** The api's detail for a person row that was removed already (`rules/service.py`). */
const ENTRY_ALREADY_GONE = "That entry is already gone.";

async function personRuleWrite(
    c: Context,
    write: (targetId: string) => Promise<unknown>,
): Promise<Response> {
    const targetId = c.req.param("userId") ?? "";
    const modalId = `household-member-rules-${targetId}`;
    try {
        await write(targetId);
    } catch (err) {
        if (err instanceof ApiCallError && err.status === 404) {
            // The api's 404 is either the person (no sheet to reopen) or the
            // row itself, which 767f9128 reported in the person's sheet.
            const gone = err.detail === ENTRY_ALREADY_GONE;
            const page = await householdFormError(
                c,
                new Error(
                    gone
                        ? ENTRY_ALREADY_GONE
                        : "That person is not in this household.",
                ),
                gone ? modalId : undefined,
            );
            return c.html(page.html, page.status);
        }
        if (err instanceof ApiCallError && err.status === 403) {
            const page = await householdFormError(
                c,
                new Error("You can only edit your own rules."),
                modalId,
            );
            return c.html(page.html, page.status);
        }
        const page = await householdFormError(c, err, modalId);
        return c.html(page.html, page.status);
    }
    // toast: none
    return c.redirect("/settings/household", 303);
}

householdRoutes.post(
    "/settings/household/members/:userId/allergens",
    requireMember,
    async (c) => {
        const body = await c.req.parseBody();
        const allergen = formText(body, "allergen").trim();
        if (!isAllergenCode(allergen)) {
            const page = await householdFormError(
                c,
                new Error("Unknown allergen."),
                `household-member-rules-${c.req.param("userId")}`,
            );
            return c.html(page.html, page.status);
        }
        const otherLabel = formText(body, "other_label").trim();
        return personRuleWrite(c, (user_id) =>
            unwrap(
                webApi(c).POST("/api/v1/rules/members/{user_id}/allergens", {
                    params: { path: { user_id } },
                    body: {
                        allergen,
                        ...(otherLabel ? { other_label: otherLabel } : {}),
                    },
                }),
            ),
        );
    },
);

householdRoutes.post(
    "/settings/household/members/:userId/dislikes",
    requireMember,
    async (c) => {
        const body = await c.req.parseBody();
        const displayName = formText(body, "display_name");
        return personRuleWrite(c, (user_id) =>
            unwrap(
                webApi(c).POST("/api/v1/rules/members/{user_id}/dislikes", {
                    params: { path: { user_id } },
                    body: { display_name: displayName },
                }),
            ),
        );
    },
);

householdRoutes.post(
    "/settings/household/members/:userId/rules",
    requireMember,
    async (c) => {
        const body = await c.req.parseBody();
        const text = formText(body, "body");
        return personRuleWrite(c, (user_id) =>
            unwrap(
                webApi(c).POST("/api/v1/rules/members/{user_id}/rules", {
                    params: { path: { user_id } },
                    body: { body: text },
                }),
            ),
        );
    },
);

const PERSON_RULE_KINDS = new Set(["rules", "allergens", "dislikes"] as const);
type PersonRowKind = "rules" | "allergens" | "dislikes";

householdRoutes.post(
    "/settings/household/members/:userId/:kind/:id/remove",
    requireMember,
    async (c) => {
        const kind = c.req.param("kind");
        if (!PERSON_RULE_KINDS.has(kind as PersonRowKind)) return c.notFound();
        const rowId = c.req.param("id");
        if (!UUID.test(rowId)) {
            const page = await householdFormError(
                c,
                new Error("That row was not found."),
                `household-member-rules-${c.req.param("userId")}`,
            );
            return c.html(page.html, page.status);
        }
        return personRuleWrite(c, (user_id) =>
            unwrapEmpty(
                webApi(c).DELETE(
                    "/api/v1/rules/members/{user_id}/{kind}/{row_id}",
                    {
                        params: {
                            path: {
                                user_id,
                                kind: kind as PersonRowKind,
                                row_id: rowId,
                            },
                        },
                    },
                ),
            ),
        );
    },
);

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

// The owner raises a member to admin or lowers an admin back to member. The
// owner keeps ownership either way.
householdRoutes.post(
    "/settings/household/members/:userId/role",
    requireOwner,
    async (c) => {
        const body = await c.req.parseBody();
        const targetId = c.req.param("userId");
        const nobody = noSuchMember(c, targetId);
        if (nobody) return nobody;
        // The value goes to the api as posted: it judges the person first (not
        // in the household, the owner's own role) and the value after, in
        // 767f9128's order, so a forged value gets the same words. The contract
        // types it admin | member; the api takes any value and refuses the
        // rest with "Choose admin or member.".
        const role = formText(body, "role") as "admin" | "member";
        try {
            await unwrap(
                webApi(c).PUT("/api/v1/household/members/{user_id}/role", {
                    params: { path: { user_id: targetId } },
                    body: { role },
                }),
            );
        } catch (err) {
            const page = await memberActionError(c, targetId, err);
            return c.html(page.html, page.status);
        }
        // toast: none. The page shows the new role.
        return c.redirect(
            `/settings/household/members/${encodeURIComponent(targetId)}`,
            303,
        );
    },
);

function formAllergens(
    body: Record<string, string | File | (string | File)[]>,
): string[] {
    const raw = body.allergens;
    if (Array.isArray(raw)) {
        return raw.filter(
            (value): value is string => typeof value === "string",
        );
    }
    if (typeof raw === "string" && raw) return [raw];
    return [];
}

function formOptionalNutrient(
    body: Record<string, string | File>,
    key: string,
): number | null {
    const raw = formText(body, key).trim();
    if (raw === "") return null;
    return Number(raw);
}

async function foodsFormError(
    userId: string,
    err: unknown,
    openModalId?: string,
    typed?: Record<string, string | string[]>,
) {
    const message =
        err instanceof FoodsInputError
            ? err.message
            : err instanceof Error
              ? err.message
              : "Could not update foods.";
    const page = await renderSettingsSavedV2Route(userId, {
        error: message,
        openModalId,
        typed,
    });
    return { html: page.html, status: 400 as const };
}

householdRoutes.post(
    "/settings/household/items/merge",
    requireMember,
    async (c) => {
        const userId = c.get("userId");
        const member = siteMember(c);
        const body = await c.req.parseBody();
        try {
            // The sheet opens with no Keep chosen, so a merge sent without one
            // is refused in place rather than merged into a food nobody picked.
            if (formText(body, "keep_id") === "") {
                throw new FoodsInputError("Choose the food to keep.");
            }
            await mergeLiveFoods(
                member.householdId,
                formText(body, "keep_id"),
                formText(body, "drop_id"),
                liveFoodsStore(),
            );
        } catch (err) {
            const page = await foodsFormError(
                userId,
                err,
                FOODS_MERGE_MODAL_ID,
                {
                    keep_id: formText(body, "keep_id"),
                    drop_id: formText(body, "drop_id"),
                },
            );
            return c.html(page.html, page.status);
        }
        // toast: none
        return c.redirect("/settings/saved", 303);
    },
);

householdRoutes.post(
    "/settings/household/items/:id/archive",
    requireMember,
    async (c) => {
        const userId = c.get("userId");
        const member = siteMember(c);
        const foodId = c.req.param("id");
        const store = liveFoodsStore();
        try {
            await updateFood(store, member.householdId, foodId, {
                archived: true,
            });
        } catch (err) {
            const page = await foodsFormError(userId, err);
            return c.html(page.html, page.status);
        }
        // toast: none
        return c.redirect("/settings/saved", 303);
    },
);

/**
 * The aliases a food form posts. `alias_lines` is one alias per line, so an
 * alias may hold a comma ("salt, kosher"); the older `aliases` field is
 * comma-separated. A form that posts neither leaves the food's aliases alone.
 */
function postedAliases(
    body: Record<string, string | File>,
): string[] | undefined {
    const split = (raw: string, on: RegExp) =>
        raw
            .split(on)
            .map((part) => part.trim())
            .filter(Boolean);
    if ("alias_lines" in body) {
        return split(formText(body, "alias_lines"), /\r?\n/);
    }
    if ("aliases" in body) return split(formText(body, "aliases"), /,/);
    return undefined;
}

/** What an edit posted, for a refused save to reopen the sheet with. */
function typedFoodForm(
    body: Record<string, string | File | (string | File)[]>,
): Record<string, string | string[]> {
    const typed: Record<string, string | string[]> = {};
    for (const key of Object.keys(body)) {
        if (key === "allergens") continue;
        typed[key] = formText(body, key);
    }
    typed.allergens = formAllergens(body);
    return typed;
}

householdRoutes.post(
    "/settings/household/items/:id",
    requireMember,
    async (c) => {
        const userId = c.get("userId");
        const member = siteMember(c);
        const foodId = c.req.param("id");
        const body = await c.req.parseBody({ all: true });
        const asText = body as Record<string, string | File>;
        const store = liveFoodsStore();
        const patch = {
            name: formText(asText, "name"),
            brand: formText(asText, "brand"),
            aliases: postedAliases(asText),
            defaultUnit: formText(asText, "default_unit"),
            gramsPerEach: formOptionalNutrient(asText, "grams_per_each"),
            gramsPerMl: formOptionalNutrient(asText, "grams_per_ml"),
            calories: formOptionalNutrient(asText, "calories"),
            proteinG: formOptionalNutrient(asText, "protein_g"),
            carbsG: formOptionalNutrient(asText, "carbs_g"),
            fatG: formOptionalNutrient(asText, "fat_g"),
            fiberG: formOptionalNutrient(asText, "fiber_g"),
            sugarG: formOptionalNutrient(asText, "sugar_g"),
            alcoholG: formOptionalNutrient(asText, "alcohol_g"),
            caffeineMg: formOptionalNutrient(asText, "caffeine_mg"),
            allergens: formAllergens(body),
            archived: formText(asText, "archived") === "1",
        };
        const settings = liveSettingsStore();
        try {
            if (
                "usual_amount" in asText ||
                "usual_unit" in asText ||
                "usual_store_id" in asText
            ) {
                const usualAmountRaw = formText(asText, "usual_amount").trim();
                const usualUnitRaw = formText(asText, "usual_unit").trim();
                const usualStoreRaw = formText(asText, "usual_store_id").trim();
                await parseUsualPurchase(
                    member.householdId,
                    {
                        usualStoreId:
                            usualStoreRaw === "" ? null : usualStoreRaw,
                        usualAmount: {
                            amount:
                                usualAmountRaw === ""
                                    ? null
                                    : Number(usualAmountRaw),
                            unit: usualUnitRaw === "" ? null : usualUnitRaw,
                        },
                    },
                    settings,
                );
                Object.assign(patch, {
                    usualStoreId: usualStoreRaw === "" ? null : usualStoreRaw,
                    usualAmount: {
                        amount:
                            usualAmountRaw === ""
                                ? null
                                : Number(usualAmountRaw),
                        unit: usualUnitRaw === "" ? null : usualUnitRaw,
                    },
                });
            }
            await buildFoodUpdate(store, member.householdId, foodId, patch, {
                stores: settings,
            });
            if ("generic_food_id" in asText) {
                const raw = formText(asText, "generic_food_id");
                await linkProduct(
                    store,
                    member.householdId,
                    foodId,
                    raw.trim() === "" ? null : raw.trim(),
                    { notify: liveNotifier(member.householdId, userId) },
                );
            }
            if ("usual_product_id" in asText) {
                const raw = formText(asText, "usual_product_id");
                await setUsualProduct(
                    store,
                    member.householdId,
                    foodId,
                    raw.trim() === "" ? null : raw.trim(),
                    {
                        stores: settings,
                        notify: liveNotifier(member.householdId, userId),
                    },
                );
            }
            await updateFood(store, member.householdId, foodId, patch, {
                stores: settings,
            });
        } catch (err) {
            const page = await foodsFormError(
                userId,
                err,
                `food-edit-${foodId}`,
                typedFoodForm(body),
            );
            return c.html(page.html, page.status);
        }
        // toast: none
        return c.redirect("/settings/saved", 303);
    },
);

function noticeDeps(): NoticesForDeps {
    return {
        foods: liveFoodsStore(),
        fridge: liveFridgeStore(),
        recipes: liveRecipesStore(),
        dismissals: liveNoticeDismissalsStore(),
        grocery: liveGroceryStore(),
    };
}

// Settings › Saved foods & recipes › Possible duplicates and one pair's compare
// page. Merge and keep-separate post to the routes further down.
householdRoutes.get(DUPLICATES_PATH, requireSiteUser, async (c) => {
    const page = await renderSettingsDuplicatesRoute(c.get("userId"));
    return c.html(page.html, page.status);
});

householdRoutes.get(`${DUPLICATES_PATH}/:a/:b`, requireSiteUser, async (c) => {
    const page = await renderSettingsDuplicateCompareRoute(
        c.get("userId"),
        c.req.param("a"),
        c.req.param("b"),
    );
    return c.html(page.html, page.status);
});

// The list's old address. An exact route, not a LEGACY_PATH_MOVES entry: those
// prefix-match every method, so the merge and keep-separate posts below would
// answer 308 instead of acting.
householdRoutes.get(
    "/settings/household/possible-duplicates",
    requireSiteUser,
    (c) => c.redirect(`${DUPLICATES_PATH}${new URL(c.req.url).search}`, 301),
);

/**
 * A refused merge or keep-separate: the compare page it came from (404 when
 * the pair is no longer a suggestion falls back to the list) or the list.
 */
async function duplicatesRefusal(
    userId: string,
    input: {
        foodA: string;
        foodB: string;
        back: string;
        view: string;
        message: string;
        mergePost?: DuplicateMergePost;
    },
) {
    const fromCompare =
        input.back !== DUPLICATES_PATH ||
        input.view === DUPLICATES_VIEW_COMPARE;
    if (fromCompare) {
        const page = await renderSettingsDuplicateCompareRoute(
            userId,
            input.foodA,
            input.foodB,
            { error: input.message, mergePost: input.mergePost },
        );
        if (page.status !== 404) {
            return {
                status: page.status === 200 ? (400 as const) : page.status,
                html: page.html,
            };
        }
    }
    const page = await renderSettingsDuplicatesRoute(userId, {
        error: input.message,
    });
    return {
        status: page.status === 200 ? (400 as const) : page.status,
        html: page.html,
    };
}

householdRoutes.post(
    "/settings/household/possible-duplicates/keep-separate",
    requireMember,
    async (c) => {
        const userId = c.get("userId");
        const member = siteMember(c);
        const body = await c.req.parseBody();
        const subjectId = formText(body, "subject_id");
        const relatedId = formText(body, "related_id");
        const back = duplicatesBackFrom(formText(body, "back"));
        try {
            const today = await householdToday(member.householdId);
            await dismissNotice(
                noticeDeps(),
                member.householdId,
                userId,
                {
                    code: "food.possible_duplicate",
                    subjectKind: "food",
                    subjectId,
                    relatedId,
                },
                { today },
            );
        } catch (err) {
            const message =
                err instanceof NoticeDismissError
                    ? err.message
                    : err instanceof Error
                      ? err.message
                      : "Could not keep foods separate.";
            const page = await duplicatesRefusal(userId, {
                foodA: subjectId,
                foodB: relatedId,
                back,
                view: formText(body, "view"),
                message,
            });
            return c.html(page.html, page.status);
        }
        // Success goes to the list even from a compare `back`: the pair is gone,
        // so its compare page would 404. A refusal keeps `back` (above).
        // toast: none
        return c.redirect(DUPLICATES_PATH, 303);
    },
);

function parseMergePicks(
    body: Record<string, string | File>,
): Partial<Record<MergePairPickField, string>> {
    const picks: Partial<Record<MergePairPickField, string>> = {};
    for (const wire of MERGE_PAIR_PICK_FIELDS) {
        const key = `pick_${wire}`;
        if (key in body) {
            picks[wire] = formText(body, key);
        }
    }
    return picks;
}

householdRoutes.post(
    "/settings/household/possible-duplicates/merge",
    requireMember,
    async (c) => {
        const userId = c.get("userId");
        const member = siteMember(c);
        const body = await c.req.parseBody({ all: true });
        const asText = body as Record<string, string | File>;
        const foodA = formText(asText, "food_a");
        const foodB = formText(asText, "food_b");
        const keepId = formText(asText, "keep_id");
        const back = duplicatesBackFrom(formText(asText, "back"));
        const mergePost = {
            foodA,
            foodB,
            keepId,
            picks: parseMergePicks(asText),
        };
        try {
            if (keepId !== foodA && keepId !== foodB) {
                throw new FoodsInputError(
                    "Keep must be one of the two foods in this pair.",
                );
            }
            const dropId = keepId === foodA ? foodB : foodA;
            await mergeLiveFoodPair(member.householdId, {
                keepId,
                dropId,
                picks: mergePost.picks,
            });
        } catch (err) {
            const message =
                err instanceof FoodsInputError
                    ? err.message
                    : err instanceof Error
                      ? err.message
                      : "Could not merge foods.";
            const page = await duplicatesRefusal(userId, {
                foodA,
                foodB,
                back,
                view: formText(asText, "view"),
                message,
                mergePost,
            });
            return c.html(page.html, page.status);
        }
        // Success goes to the list even from a compare `back`: the pair is gone,
        // so its compare page would 404. A refusal keeps `back` (above).
        // toast: none
        return c.redirect(DUPLICATES_PATH, 303);
    },
);

function invitesBackHref(c: Context, from?: string) {
    return settingsBackHref({
        from,
        referer: c.req.header("referer"),
        origin: getBaseUrl(c),
    });
}

householdRoutes.get(
    "/settings/household/invites",
    viewFirst(SETTINGS_INVITES_VIEW),
    requireAction("member.manage"),
    async (c) => {
        const page = await householdInvitesPage(
            c,
            invitesBackHref(c, c.req.query("from")),
        );
        return c.html(page.html, page.status);
    },
);

householdRoutes.post(
    "/settings/household/invites",
    requireAction("member.manage"),
    async (c) => {
        const body = await c.req.parseBody();
        const backHref = invitesBackHref(c, formText(body, "from"));
        let code: string;
        try {
            ({ code } = await unwrap(
                webApi(c).POST("/api/v1/household/invites"),
            ));
        } catch (err) {
            if (!shownRefusal(err)) throw err;
            const page = await householdInvitesPage(c, backHref, {
                error: refusalMessage(err, "Could not create invite."),
            });
            return c.html(page.html, 400);
        }
        const page = await householdInvitesPage(c, backHref, {
            createdCode: code,
        });
        return c.html(page.html, page.status);
    },
);

householdRoutes.post(
    "/settings/household/invites/revoke",
    requireAction("member.manage"),
    async (c) => {
        const body = await c.req.parseBody();
        const backHref = invitesBackHref(c, formText(body, "from"));
        const inviteId = formText(body, "invite_id");
        if (!inviteId || !isInviteId(inviteId)) {
            return c.text("Bad Request", 400);
        }
        await unwrapEmpty(
            webApi(c).DELETE("/api/v1/household/invites/{invite_id}", {
                params: { path: { invite_id: inviteId } },
            }),
        );
        return c.redirect(
            `/settings/household/invites${backHref !== "/" ? `?from=${encodeURIComponent(backHref)}` : ""}`,
            303,
        );
    },
);
