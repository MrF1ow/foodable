// The api's Kitchen answers (`/api/v1/kitchen`, the catalog rows, the rules and
// the dismissals the Kitchen pages read) over the TS stores, for the web's tests
// while those stores still exist (P16-P18). Each write runs the TS function the
// web route ran before it moved to the api, so a memory or db test keeps its
// data and its ledger; a TS refusal answers as the api's would (422 with the
// sentence, 409 with the similar foods, 404 for an unknown id).
// Every import is dynamic, so a test's `mock.module` applies.
import type { Food } from "../domain/foods.js";
import type { FridgeItem } from "../domain/fridge.js";
import type { GroceryLine } from "../domain/grocery.js";
import type { ScoreChoice } from "../domain/product-score.js";
import { problem, type FakeApi, type FakeRequest } from "./fake-api.js";
import { caller } from "./ts-backed-api.js";

type Json = Record<string, unknown>;

function body(req: FakeRequest): Json {
    return (req.body as Json | undefined) ?? {};
}

async function similarWire(err: unknown): Promise<Json[] | null> {
    const { SimilarFoodsError } = await import("../domain/foods.js");
    if (!(err instanceof SimilarFoodsError)) return null;
    return err.entries.map((e) => ({
        name: e.name,
        candidates: e.candidates.map((c) => ({
            food_id: c.food.id,
            name: c.food.name,
            brand: c.food.brand,
            why: c.why,
        })),
    }));
}

/** The TS domain's refusals: what the api answers as 422 with the sentence. */
const REFUSALS = new Set([
    "BulkSelectionError",
    "FoodsInputError",
    "FridgeInputError",
    "GroceryInputError",
    "MealItemsError",
    "NotedGroceryLineAmountRequiredError",
    "RulesInputError",
    "ScoreSettingsInputError",
    "SettingsInputError",
    "StockInputError",
    "UsualInputError",
]);

/**
 * A TS refusal as the api's problem: 409 for similar foods, 422 for a domain
 * refusal; anything else (a database failure) is the api's 500.
 */
export async function kitchenRefused(err: unknown): Promise<Response> {
    const similar = await similarWire(err);
    const message = err instanceof Error ? err.message : String(err);
    if (similar) return problem(409, "conflict", message, { similar });
    if (err instanceof Error && REFUSALS.has(err.constructor.name)) {
        // A Usuals refusal names the sheet's input it is about.
        const field = (err as { field?: unknown }).field;
        return problem(
            422,
            "invalid_input",
            message,
            typeof field === "string" ? { field } : {},
        );
    }
    return problem(500, "internal");
}

export function foodRowOut(f: Food): Json {
    const q = f.offQuality;
    return {
        id: f.id,
        household_id: f.householdId,
        kind: f.kind,
        name: f.name,
        normalized_name: f.normalizedName,
        brand: f.brand,
        default_unit: f.defaultUnit,
        grams_per_each: f.gramsPerEach,
        grams_per_ml: f.gramsPerMl,
        serving: f.serving,
        nutrition_basis: f.nutritionBasis,
        calories: f.calories,
        protein_g: f.proteinG,
        carbs_g: f.carbsG,
        fat_g: f.fatG,
        fiber_g: f.fiberG,
        sugar_g: f.sugarG,
        saturated_fat_g: f.saturatedFatG,
        alcohol_g: f.alcoholG,
        caffeine_mg: f.caffeineMg,
        nutrition_source: f.nutritionSource,
        off_nutrient_levels: f.offNutrientLevels,
        allergens: f.allergens,
        off_source_id: f.offSourceId,
        generic_food_id: f.genericFoodId,
        usual_product_id: f.usualProductId,
        usual_store_id: f.usualStoreId,
        usual_amount: f.usualAmount,
        restock_schedule: f.restockSchedule,
        restock_every_weeks: f.restockEveryWeeks,
        restock_paused: f.restockPaused,
        restock_when_low: f.restockWhenLow,
        restock_low_level: f.restockLowLevel,
        last_restocked_on: f.lastRestockedOn,
        usual_added_at: f.usualAddedAt,
        off_quality: q
            ? {
                  nutriscore_grade: q.nutriscoreGrade,
                  nova_group: q.novaGroup,
                  ecoscore_grade: q.ecoscoreGrade,
                  additives: q.additives,
                  allergens_tags: q.allergensTags,
                  traces_tags: q.tracesTags,
                  ingredients_analysis_tags: q.ingredientsAnalysisTags,
                  labels_tags: q.labelsTags,
                  fetched_at: q.fetchedAt,
              }
            : null,
        created_by: f.createdBy,
        archived_at: f.archivedAt,
        created_at: f.createdAt,
        updated_at: f.updatedAt,
    };
}

export function fridgeItemOut(i: FridgeItem): Json {
    return {
        id: i.id,
        household_id: i.householdId,
        location_id: i.locationId,
        kind: i.kind,
        display_name: i.displayName,
        amount: i.quantity.amount,
        unit: i.quantity.unit,
        food_id: i.foodId,
        purchased_on: i.purchasedOn ?? null,
        opened_on: i.openedOn ?? null,
        expires_on: i.expiresOn ?? null,
    };
}

export function groceryLineOut(l: GroceryLine): Json {
    return {
        id: l.id,
        household_id: l.householdId,
        store_id: l.storeId,
        section_id: l.sectionId,
        kind: l.kind,
        display_name: l.displayName,
        amount: l.quantity.amount,
        unit: l.quantity.unit,
        food_id: l.foodId,
        checked: l.checked,
        source: l.source,
        source_fridge_item_id: l.sourceFridgeItemId ?? null,
        note: l.note ?? null,
    };
}

async function catalogOut(householdId: string, also: string[]): Promise<Json> {
    const { liveFoodsStore } = await import("../db/foods.js");
    const { foodsByIds } = await import("../domain/foods.js");
    const store = liveFoodsStore();
    const listed = await store.listFoods(householdId);
    const aliases = await store.listAllAliases(householdId);
    const barcoded = await store.listBarcodedFoodIds(householdId);
    const live = new Map(listed.map((f) => [f.id, f]));
    const asked = [...new Set(also)];
    const found = await foodsByIds(
        store,
        householdId,
        asked.filter((id) => !live.has(id)),
    );
    const extra = [...found.values()];
    const usual = [
        ...new Set(
            [...asked.flatMap((id) => live.get(id) ?? []), ...extra]
                .map((f) => f.usualProductId)
                .filter(
                    (id): id is string =>
                        !!id && !live.has(id) && !found.has(id),
                ),
        ),
    ];
    if (usual.length > 0) {
        extra.push(...(await foodsByIds(store, householdId, usual)).values());
    }
    return {
        foods: listed.map(foodRowOut),
        aliases: Object.fromEntries(aliases),
        barcoded_food_ids: [...barcoded].sort(),
        extra: extra.map(foodRowOut),
    };
}

function choiceOut(choice: ScoreChoice | null): Json | null {
    return choice ? { preset: choice.preset, weights: choice.weights } : null;
}

async function memberOr403(req: FakeRequest) {
    const member = await caller(req);
    return member ?? null;
}

async function fridgeRowsOut(householdId: string): Promise<Json> {
    const { liveFridgeStore } = await import("../db/fridge.js");
    const { listFridge } = await import("../domain/fridge.js");
    const { householdToday } = await import("../db/restock.js");
    const [snapshot, today] = await Promise.all([
        listFridge(liveFridgeStore(), householdId),
        householdToday(householdId),
    ]);
    return {
        today,
        locations: snapshot.locations.map((l) => ({
            id: l.id,
            household_id: l.householdId,
            name: l.name,
            sort_order: l.sortOrder,
        })),
        items: snapshot.items.map(fridgeItemOut),
    };
}

async function groceryRowsOut(householdId: string): Promise<Json> {
    const { liveGroceryStore } = await import("../db/grocery.js");
    const { liveSettingsStore } = await import("../db/settings.js");
    const { listGrocery } = await import("../domain/grocery.js");
    const settings = liveSettingsStore();
    const [snapshot, prefs] = await Promise.all([
        listGrocery(liveGroceryStore(), settings, householdId),
        settings.getGroceryPreferences(householdId),
    ]);
    return {
        stores: snapshot.stores.map((s) => ({
            id: s.id,
            household_id: s.householdId,
            name: s.name,
            sort_order: s.sortOrder,
        })),
        sections: snapshot.sections.map((s) => ({
            id: s.id,
            household_id: s.householdId,
            store_id: s.storeId,
            name: s.name,
            sort_order: s.sortOrder,
            hidden: s.hidden,
            is_other: s.isOther,
        })),
        lines: snapshot.lines.map(groceryLineOut),
        preferences: {
            default_store_id: prefs.defaultStoreId,
            use_usual_store: prefs.useUsualStore,
        },
    };
}

async function rulesOut(householdId: string): Promise<Json> {
    const { liveRulesStore } = await import("../db/rules.js");
    const { liveSettingsStore } = await import("../db/settings.js");
    const { listHouseholdMembers } = await import("../db/household.js");
    const rules = liveRulesStore();
    const stores = await liveSettingsStore().listStores(householdId);
    const members = await listHouseholdMembers(householdId);
    const storeRules: Json[] = [];
    for (const store of stores) {
        for (const rule of await rules.listStoreRules(store.id)) {
            storeRules.push({
                store_id: store.id,
                store_name: store.name,
                id: rule.id,
                body: rule.body,
            });
        }
    }
    // A memory test's rules store may hold only what the Kitchen reads (store
    // rules and allergens); the rest answers empty.
    const person: Json[] = [];
    for (const m of members) {
        const own = rules.listPersonRules
            ? await rules.listPersonRules(householdId, m.userId)
            : [];
        const dislikes = rules.listDislikes
            ? await rules.listDislikes(householdId, m.userId)
            : [];
        person.push({
            user_id: m.userId,
            display_name: m.displayName,
            rules: own.map((r) => ({ id: r.id, body: r.body })),
            allergens: (await rules.listAllergens(householdId, m.userId)).map(
                (a) => ({ allergen: a.allergen, other_label: a.otherLabel }),
            ),
            dislikes: dislikes.map((d) => d.displayName),
        });
    }
    return { store_rules: storeRules, person };
}

/** The fridge item, or the api's 404. */
async function itemOr404(
    householdId: string,
    itemId: string,
): Promise<FridgeItem | Response> {
    const { liveFridgeStore } = await import("../db/fridge.js");
    const items = await liveFridgeStore().listItems(householdId);
    return items.find((row) => row.id === itemId) ?? problem(404, "not_found");
}

export function installTsBackedKitchen(fake: FakeApi): void {
    // ---- reads
    fake.fallback("GET", "/api/v1/foods/food-rows", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        return {
            json: await catalogOut(
                member.householdId,
                req.query.getAll("also"),
            ),
        };
    });
    fake.fallback("GET", "/api/v1/foods/score-settings/me", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { liveScoreSettingsStore } =
            await import("../db/score-settings.js");
        const { scoreSettingsForViewer } =
            await import("../domain/score-settings.js");
        const s = await scoreSettingsForViewer(
            liveScoreSettingsStore(),
            member.householdId,
            member.userId,
        );
        return {
            json: {
                member: choiceOut(s.member),
                household_default: choiceOut(s.householdDefault),
                weights: s.weights,
                preset: s.preset,
                warn_traces: s.warnTraces,
                compare_goals: s.compareGoals,
            },
        };
    });
    fake.fallback("GET", "/api/v1/kitchen/fridge-rows", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        return { json: await fridgeRowsOut(member.householdId) };
    });
    fake.fallback("GET", "/api/v1/kitchen/grocery-rows", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        return { json: await groceryRowsOut(member.householdId) };
    });
    fake.fallback("GET", "/api/v1/rules", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        return { json: await rulesOut(member.householdId) };
    });
    fake.fallback("GET", "/api/v1/notices/dismissals", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { liveNoticeDismissalsStore } =
            await import("../db/notice-dismissals.js");
        const { dismissedKeySet } =
            await import("../domain/notice-dismissals.js");
        const rows = await liveNoticeDismissalsStore().listForHousehold(
            member.householdId,
        );
        return { json: { keys: [...dismissedKeySet(rows)] } };
    });

    // ---- Settings › Fridge places
    fake.fallback("POST", "/api/v1/kitchen/fridge-locations", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { liveFridgeStore } = await import("../db/fridge.js");
        const { addLocation } = await import("../domain/fridge.js");
        try {
            const made = await addLocation(
                liveFridgeStore(),
                member.householdId,
                String(body(req).name ?? ""),
            );
            return { status: 201, json: { id: made.id, name: made.name } };
        } catch (err) {
            return kitchenRefused(err);
        }
    });
    fake.fallback(
        "DELETE",
        "/api/v1/kitchen/fridge-locations/{id}",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const { liveFridgeStore } = await import("../db/fridge.js");
            const { liveFoodsStore } = await import("../db/foods.js");
            const { liveStockStore } = await import("../db/stock.js");
            const { run } = await import("../db/sql.js");
            const { removeFridgeLocation } = await import("../domain/stock.js");
            try {
                const result = await removeFridgeLocation(
                    liveFridgeStore(),
                    liveStockStore(),
                    liveFoodsStore(),
                    {
                        householdId: member.householdId,
                        locationId: p.id!,
                        actorUserId: member.userId,
                        transaction: run,
                    },
                );
                if (!result.removed) return problem(404, "not_found");
            } catch (err) {
                return kitchenRefused(err);
            }
            return new Response(null, { status: 204 });
        },
    );

    // ---- the fridge's writes
    fake.fallback("POST", "/api/v1/kitchen/fridge-items", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const b = body(req);
        const { liveFridgeStore } = await import("../db/fridge.js");
        const { liveFoodsStore } = await import("../db/foods.js");
        const { liveStockStore } = await import("../db/stock.js");
        const fridge = await import("../domain/fridge.js");
        const foodsDomain = await import("../domain/foods.js");
        const { addFridgeItemAdjust } = await import("../domain/stock.js");
        const { lookupBarcode } = await import("../foods.js");
        const store = liveFridgeStore();
        const foods = liveFoodsStore();
        const householdId = member.householdId;
        const locationId = String(b.location_id ?? "");
        const amount = Number(b.amount);
        const unit = typeof b.unit === "string" ? b.unit : "";
        const foodId = typeof b.food_id === "string" ? b.food_id : "";
        try {
            const prepared =
                b.kind === "supply"
                    ? await fridge.prepareAddSupply(store, foods, {
                          householdId,
                          locationId,
                          name: String(b.name ?? ""),
                          amount,
                          unit,
                          foodId: foodId || undefined,
                      })
                    : foodId
                      ? await fridge.prepareAddFoodById(store, foods, {
                            householdId,
                            locationId,
                            foodId,
                            amount,
                            unit,
                        })
                      : b.barcode
                        ? await fridge.prepareAddFoodById(store, foods, {
                              householdId,
                              locationId,
                              foodId: (
                                  await foodsDomain.findOrCreateFoodByBarcodeResult(
                                      foods,
                                      householdId,
                                      String(b.barcode),
                                      (code) =>
                                          lookupBarcode(code, { householdId }),
                                  )
                              ).food.id,
                              amount,
                              unit,
                          })
                        : await fridge.prepareAddManualFood(store, foods, {
                              householdId,
                              locationId,
                              name: String(b.name ?? ""),
                              amount,
                              unit,
                              onSimilar: b.new_food ? "create" : "ask",
                          });
            const added = await addFridgeItemAdjust(
                store,
                liveStockStore(),
                foods,
                {
                    householdId: prepared.householdId,
                    foodId: prepared.food.id,
                    amount: prepared.amount,
                    unit: prepared.unit,
                    locationId: prepared.locationId,
                    actorUserId: member.userId,
                },
            );
            if (b.kind !== "supply" && foodId && b.remember_alias) {
                await foodsDomain.rememberAliasForChoice(
                    foods,
                    householdId,
                    foodId,
                    String(b.remember_alias),
                );
            }
            return {
                status: 201,
                json: added.item ? fridgeItemOut(added.item) : null,
            };
        } catch (err) {
            return kitchenRefused(err);
        }
    });
    fake.fallback(
        "PATCH",
        "/api/v1/kitchen/fridge-items/{id}",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const found = await itemOr404(member.householdId, p.id!);
            if (found instanceof Response) return found;
            const b = body(req);
            const { liveFridgeStore } = await import("../db/fridge.js");
            const { liveFoodsStore } = await import("../db/foods.js");
            const { liveStockStore } = await import("../db/stock.js");
            const { moveItem } = await import("../domain/fridge.js");
            const { updateFridgeItemQuantityAdjust } =
                await import("../domain/stock.js");
            const store = liveFridgeStore();
            try {
                if (typeof b.amount === "number") {
                    await updateFridgeItemQuantityAdjust(
                        store,
                        liveStockStore(),
                        liveFoodsStore(),
                        {
                            householdId: member.householdId,
                            itemId: p.id!,
                            amount: b.amount,
                            unit: typeof b.unit === "string" ? b.unit : "",
                            actorUserId: member.userId,
                        },
                    );
                }
                if (typeof b.location_id === "string") {
                    await moveItem(
                        store,
                        member.householdId,
                        p.id!,
                        b.location_id,
                    );
                }
                if (Object.hasOwn(b, "expires_on")) {
                    const raw =
                        typeof b.expires_on === "string"
                            ? b.expires_on.trim()
                            : "";
                    const items = await store.listItems(member.householdId);
                    const current = items.find((row) => row.id === p.id);
                    if (current) {
                        await store.updateItem({
                            ...current,
                            expiresOn: raw || null,
                        });
                    }
                }
            } catch (err) {
                return kitchenRefused(err);
            }
            const after = await itemOr404(member.householdId, p.id!);
            if (after instanceof Response) return after;
            return { json: fridgeItemOut(after) };
        },
    );
    fake.fallback(
        "DELETE",
        "/api/v1/kitchen/fridge-items/{id}",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const { liveFridgeStore } = await import("../db/fridge.js");
            const { liveFoodsStore } = await import("../db/foods.js");
            const { liveStockStore } = await import("../db/stock.js");
            const { deleteFridgeItemAdjust } =
                await import("../domain/stock.js");
            try {
                const removed = await deleteFridgeItemAdjust(
                    liveFridgeStore(),
                    liveStockStore(),
                    liveFoodsStore(),
                    {
                        householdId: member.householdId,
                        itemId: p.id!,
                        actorUserId: member.userId,
                    },
                );
                if (!removed) return problem(404, "not_found");
            } catch (err) {
                return kitchenRefused(err);
            }
            return new Response(null, { status: 204 });
        },
    );
    fake.fallback(
        "POST",
        "/api/v1/kitchen/fridge-items/{id}/eat",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const found = await itemOr404(member.householdId, p.id!);
            if (found instanceof Response) return found;
            return eatItem(member, p.id!, body(req));
        },
    );
    fake.fallback(
        "POST",
        "/api/v1/kitchen/fridge-items/{id}/discard",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const found = await itemOr404(member.householdId, p.id!);
            if (found instanceof Response) return found;
            const { liveFridgeStore } = await import("../db/fridge.js");
            const { liveFoodsStore } = await import("../db/foods.js");
            const { liveStockStore } = await import("../db/stock.js");
            const { discardFridgeItem } = await import("../domain/stock.js");
            const b = body(req);
            try {
                await discardFridgeItem(
                    liveFridgeStore(),
                    liveStockStore(),
                    liveFoodsStore(),
                    {
                        householdId: member.householdId,
                        itemId: p.id!,
                        amount:
                            typeof b.amount === "number" ? b.amount : undefined,
                        actorUserId: member.userId,
                    },
                );
            } catch (err) {
                return kitchenRefused(err);
            }
            const left = await itemOr404(member.householdId, p.id!);
            return {
                json: {
                    item: left instanceof Response ? null : fridgeItemOut(left),
                    shortfall: null,
                },
            };
        },
    );
    fake.fallback(
        "POST",
        "/api/v1/kitchen/fridge-items/{id}/freeze",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const found = await itemOr404(member.householdId, p.id!);
            if (found instanceof Response) return found;
            const { liveFridgeStore } = await import("../db/fridge.js");
            const { freezeFridgeItem } = await import("../domain/fridge.js");
            try {
                const saved = await freezeFridgeItem(
                    liveFridgeStore(),
                    member.householdId,
                    p.id!,
                    String(body(req).expires_on ?? ""),
                );
                return { json: fridgeItemOut(saved) };
            } catch (err) {
                return kitchenRefused(err);
            }
        },
    );
    fake.fallback(
        "POST",
        "/api/v1/kitchen/fridge-items/{id}/grocery-lines",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const found = await itemOr404(member.householdId, p.id!);
            if (found instanceof Response) return found;
            const { liveFridgeStore } = await import("../db/fridge.js");
            const { liveFoodsStore } = await import("../db/foods.js");
            const { liveGroceryStore } = await import("../db/grocery.js");
            const { liveSettingsStore } = await import("../db/settings.js");
            const { addFridgeItemToGrocery } =
                await import("../domain/grocery.js");
            try {
                const result = await addFridgeItemToGrocery(
                    liveGroceryStore(),
                    liveSettingsStore(),
                    liveFoodsStore(),
                    liveFridgeStore(),
                    { householdId: member.householdId, itemId: p.id! },
                );
                return {
                    status: result.added ? 201 : 200,
                    json: {
                        added: result.added,
                        line: groceryLineOut(result.line),
                    },
                };
            } catch (err) {
                return kitchenRefused(err);
            }
        },
    );
}

/** The grocery list's writes, as the web routes ran them on the TS stores. */
export function installTsBackedGrocery(fake: FakeApi): void {
    fake.fallback("POST", "/api/v1/kitchen/grocery-lines", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const b = body(req);
        const { liveGroceryStore } = await import("../db/grocery.js");
        const { liveSettingsStore } = await import("../db/settings.js");
        const { liveFoodsStore } = await import("../db/foods.js");
        const grocery = await import("../domain/grocery.js");
        const foodsDomain = await import("../domain/foods.js");
        const { lookupBarcode, normalizeBarcode } = await import("../foods.js");
        const store = liveGroceryStore();
        const settings = liveSettingsStore();
        const foods = liveFoodsStore();
        const householdId = member.householdId;
        const storeId = typeof b.store_id === "string" ? b.store_id : undefined;
        const sectionId =
            typeof b.section_id === "string" ? b.section_id : undefined;
        const amount = typeof b.amount === "number" ? b.amount : undefined;
        const unit = typeof b.unit === "string" ? b.unit : undefined;
        const foodId = typeof b.food_id === "string" ? b.food_id : "";
        const barcode = typeof b.barcode === "string" ? b.barcode : "";
        const name = typeof b.name === "string" ? b.name : "";
        try {
            let line;
            if (b.kind === "supply") {
                line = await grocery.addGrocerySupply(store, settings, foods, {
                    householdId,
                    storeId,
                    sectionId,
                    name,
                    amount,
                    unit,
                    foodId: foodId || undefined,
                });
            } else {
                if (b.check_allergens) {
                    const members = await allergenMembers(householdId);
                    let preview = name;
                    let allergens: string[] | null = null;
                    if (foodId) {
                        const food = await foodsDomain.findFoodById(
                            foods,
                            householdId,
                            foodId,
                        );
                        preview = food.name;
                        const eff = await foodsDomain.effectiveFoodsByIds(
                            foods,
                            householdId,
                            [foodId],
                        );
                        allergens = eff.get(foodId)?.allergens ?? null;
                    } else if (barcode) {
                        try {
                            const hit = await lookupBarcode(
                                normalizeBarcode(barcode) ?? barcode,
                                { householdId },
                            );
                            preview = hit?.name ?? preview;
                        } catch {
                            // OFF unreachable: keep the typed name.
                        }
                    }
                    const notices = grocery.allergenNotices(
                        { kind: "grocery_line", id: "" },
                        preview,
                        members,
                        allergens,
                    );
                    if (notices.length > 0) {
                        return problem(409, "conflict", "Allergen.", {
                            allergen_notices: notices,
                            food_name: preview,
                        });
                    }
                }
                if (foodId) {
                    line = await grocery.addGroceryFoodById(
                        store,
                        settings,
                        foods,
                        {
                            householdId,
                            storeId,
                            sectionId,
                            foodId,
                            amount,
                            unit,
                        },
                    );
                    if (typeof b.remember_alias === "string") {
                        await foodsDomain.rememberAliasForChoice(
                            foods,
                            householdId,
                            foodId,
                            b.remember_alias,
                        );
                    }
                } else if (barcode) {
                    const { food } =
                        await foodsDomain.findOrCreateFoodByBarcodeResult(
                            foods,
                            householdId,
                            barcode,
                            (code) => lookupBarcode(code, { householdId }),
                        );
                    line = await grocery.addGroceryFoodById(
                        store,
                        settings,
                        foods,
                        {
                            householdId,
                            storeId,
                            sectionId,
                            foodId: food.id,
                            amount,
                            unit,
                        },
                    );
                } else {
                    line = await grocery.addGroceryManualFood(
                        store,
                        settings,
                        foods,
                        {
                            householdId,
                            storeId,
                            sectionId,
                            name,
                            amount,
                            unit,
                            onSimilar: b.new_food ? "create" : "ask",
                        },
                    );
                }
            }
            return { status: 201, json: groceryLineOut(line) };
        } catch (err) {
            return kitchenRefused(err);
        }
    });
    fake.fallback(
        "PATCH",
        "/api/v1/kitchen/grocery-lines/{id}",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const b = body(req);
            const { liveGroceryStore } = await import("../db/grocery.js");
            const { liveSettingsStore } = await import("../db/settings.js");
            const { liveFoodsStore } = await import("../db/foods.js");
            const { householdToday } = await import("../db/restock.js");
            const { checkGroceryLine } = await import("../domain/grocery.js");
            const lines = await import("../domain/grocery-lines.js");
            const grocery = liveGroceryStore();
            const householdId = member.householdId;
            try {
                const { checked, ...rest } = b;
                let line = null;
                if (Object.keys(rest).length > 0 || checked === undefined) {
                    const edit: import("../domain/grocery-lines.js").LineEdit =
                        {};
                    if (typeof rest.amount === "number")
                        edit.amount = rest.amount;
                    if (typeof rest.unit === "string") {
                        if (rest.unit.length > 40) {
                            return problem(
                                422,
                                "invalid_input",
                                "Use 40 characters or fewer for the unit.",
                            );
                        }
                        edit.unit = rest.unit;
                    }
                    if (typeof rest.note === "string") {
                        if (rest.note.length > 500) {
                            return problem(
                                422,
                                "invalid_input",
                                "Use 500 characters or fewer for the note.",
                            );
                        }
                        edit.note = rest.note;
                    }
                    if (typeof rest.store_id === "string")
                        edit.storeId = rest.store_id;
                    if (typeof rest.section === "string")
                        edit.section = rest.section;
                    const plan = await lines.planGroceryLineEdit(
                        { grocery, settings: liveSettingsStore() },
                        householdId,
                        p.id!,
                        edit,
                    );
                    if (!plan) return problem(404, "not_found");
                    line = lines.lineEditChanges(plan)
                        ? await lines.applyLineEdit(grocery, plan)
                        : plan.before;
                }
                if (typeof checked === "boolean") {
                    line = await checkGroceryLine(
                        grocery,
                        householdId,
                        p.id!,
                        checked,
                        checked
                            ? {
                                  foods: liveFoodsStore(),
                                  today: await householdToday(householdId),
                              }
                            : undefined,
                    );
                }
                if (!line) return problem(404, "not_found");
                return { json: groceryLineOut(line) };
            } catch (err) {
                return kitchenRefused(err);
            }
        },
    );
    fake.fallback(
        "DELETE",
        "/api/v1/kitchen/grocery-lines/{id}",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const { liveGroceryStore } = await import("../db/grocery.js");
            const gone = await liveGroceryStore().deleteLine(
                member.householdId,
                p.id!,
            );
            return gone === false
                ? problem(404, "not_found")
                : new Response(null, { status: 204 });
        },
    );
    fake.fallback(
        "POST",
        "/api/v1/kitchen/grocery-lines/clear-checked",
        async (req) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const { liveGroceryStore } = await import("../db/grocery.js");
            const { clearCheckedLines } = await import("../domain/grocery.js");
            try {
                const deleted = await clearCheckedLines(
                    liveGroceryStore(),
                    member.householdId,
                );
                return {
                    json: {
                        deleted: typeof deleted === "number" ? deleted : 0,
                    },
                };
            } catch (err) {
                return kitchenRefused(err);
            }
        },
    );
    const putAway = async (
        member: { householdId: string; userId: string },
        input: {
            lineIds: string[];
            locationId?: string;
            perLine?: Record<
                string,
                { locationId?: string; expiresOn?: string | null }
            >;
            productFoodIds?: Record<string, string>;
            amountOverrides?: Record<string, { amount: number }>;
        },
    ) => {
        const { liveGroceryStore } = await import("../db/grocery.js");
        const { liveFridgeStore } = await import("../db/fridge.js");
        const { liveStockStore } = await import("../db/stock.js");
        const { liveFoodsStore } = await import("../db/foods.js");
        const { householdToday } = await import("../db/restock.js");
        const stock = await import("../domain/stock.js");
        try {
            await stock.putAwayGroceryLines(
                liveGroceryStore(),
                liveFridgeStore(),
                liveStockStore(),
                liveFoodsStore(),
                {
                    householdId: member.householdId,
                    actorUserId: member.userId,
                    restockedOn: await householdToday(member.householdId),
                    ...input,
                },
            );
        } catch (err) {
            if (err instanceof stock.NotedGroceryLineAmountRequiredError) {
                return problem(422, "invalid_input", err.message, {
                    amount_required: true,
                });
            }
            return kitchenRefused(err);
        }
        return { json: { put_away: [], failed: [] } };
    };
    fake.fallback(
        "POST",
        "/api/v1/kitchen/grocery-lines/put-away",
        async (req) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const b = body(req) as {
                line_ids?: string[];
                location_id?: string;
                lines?: {
                    line_id: string;
                    location_id?: string;
                    expires_on?: string;
                    product_food_id?: string;
                    amount?: number;
                }[];
            };
            const perLine: Record<
                string,
                { locationId?: string; expiresOn?: string }
            > = {};
            const productFoodIds: Record<string, string> = {};
            const amountOverrides: Record<string, { amount: number }> = {};
            for (const row of b.lines ?? []) {
                perLine[row.line_id] = {
                    locationId: row.location_id,
                    expiresOn: row.expires_on,
                };
                if (row.product_food_id) {
                    productFoodIds[row.line_id] = row.product_food_id;
                }
                if (row.amount !== undefined) {
                    amountOverrides[row.line_id] = { amount: row.amount };
                }
            }
            return putAway(member, {
                lineIds: b.line_ids ?? [],
                locationId: b.location_id,
                perLine,
                productFoodIds:
                    Object.keys(productFoodIds).length > 0
                        ? productFoodIds
                        : undefined,
                amountOverrides:
                    Object.keys(amountOverrides).length > 0
                        ? amountOverrides
                        : undefined,
            });
        },
    );
    fake.fallback(
        "POST",
        "/api/v1/kitchen/grocery-lines/{id}/put-away",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const { liveGroceryStore } = await import("../db/grocery.js");
            const known = (
                await liveGroceryStore().listLines(member.householdId)
            ).some((line) => line.id === p.id);
            if (!known) return problem(404, "not_found");
            const b = body(req);
            return putAway(member, {
                lineIds: [p.id!],
                locationId:
                    typeof b.location_id === "string"
                        ? b.location_id
                        : undefined,
                productFoodIds:
                    typeof b.product_food_id === "string"
                        ? { [p.id!]: b.product_food_id }
                        : undefined,
                amountOverrides:
                    typeof b.amount === "number"
                        ? { [p.id!]: { amount: b.amount } }
                        : undefined,
            });
        },
    );
}

/** Each member's allergens, in the household's member order. */
async function allergenMembers(householdId: string) {
    const { listHouseholdMembers } = await import("../db/household.js");
    const { liveRulesStore } = await import("../db/rules.js");
    const rules = liveRulesStore();
    const members = await listHouseholdMembers(householdId);
    return Promise.all(
        members.map(async (m) => ({
            displayName: m.displayName,
            userId: m.userId,
            allergens: await rules.listAllergens(householdId, m.userId),
        })),
    );
}

/** `eatFridgeItem`, then the meal the web logged for a food (not a supply). */
async function eatItem(
    member: { householdId: string; userId: string },
    itemId: string,
    b: Json,
): Promise<Response | { json: Json }> {
    const { liveFridgeStore } = await import("../db/fridge.js");
    const { liveFoodsStore } = await import("../db/foods.js");
    const { liveStockStore } = await import("../db/stock.js");
    const { liveRecipesStore } = await import("../db/recipes.js");
    const { insertMeal, snapshotToMealItemWrite } =
        await import("../db/nutrition.js");
    const { findFoodById } = await import("../domain/foods.js");
    const { eatFridgeItem, fridgeEatLogsMeal } =
        await import("../domain/stock.js");
    const { descriptionFromItems, itemListDigest, resolveAndBuildMeal } =
        await import("../domain/meals.js");
    const householdId = member.householdId;
    try {
        const eaten = await eatFridgeItem(
            liveFridgeStore(),
            liveStockStore(),
            liveFoodsStore(),
            {
                householdId,
                itemId,
                amount: typeof b.amount === "number" ? b.amount : undefined,
                actorUserId: member.userId,
            },
        );
        const applied = Math.abs(eaten.movement.delta);
        const foodId = eaten.itemBefore.foodId;
        let mealId: string | null = null;
        let unknown = false;
        if (applied > 0 && foodId) {
            const food = await findFoodById(
                liveFoodsStore(),
                householdId,
                foodId,
            );
            if (fridgeEatLogsMeal(food)) {
                const { built, specs } = await resolveAndBuildMeal({
                    householdId,
                    foods: liveFoodsStore(),
                    recipes: liveRecipesStore(),
                    items: [
                        {
                            foodId,
                            amount: applied,
                            unit: eaten.itemBefore.quantity.unit,
                            name: eaten.itemBefore.displayName,
                        },
                    ],
                });
                const { meal } = await insertMeal(member.userId, {
                    description: descriptionFromItems(built.items),
                    meal_type:
                        (b.meal_type as "breakfast" | "lunch" | "dinner") ??
                        "snack",
                    calories: built.totals.calories ?? undefined,
                    protein_g: built.totals.protein_g ?? undefined,
                    carbs_g: built.totals.carbs_g ?? undefined,
                    fat_g: built.totals.fat_g ?? undefined,
                    fiber_g: built.totals.fiber_g ?? undefined,
                    sugar_g: built.totals.sugar_g ?? undefined,
                    alcohol_g: built.totals.alcohol_g ?? undefined,
                    caffeine_mg: built.totals.caffeine_mg ?? undefined,
                    items: built.items.map((item) =>
                        snapshotToMealItemWrite(item, householdId),
                    ),
                    item_digest: itemListDigest(specs),
                });
                await liveStockStore().linkMeal(
                    householdId,
                    eaten.movement.id,
                    meal.id,
                );
                mealId = meal.id;
                unknown = built.unknownItems.length > 0;
            }
        }
        const left = await itemOr404(householdId, itemId);
        return {
            json: {
                item: left instanceof Response ? null : fridgeItemOut(left),
                meal_id: mealId,
                shortfall: null,
                unknown,
            },
        };
    } catch (err) {
        return kitchenRefused(err);
    }
}

/** Settings › Stores' writes over the TS stores (as the web's routes ran them). */
export function installTsBackedStores(fake: FakeApi): void {
    async function deps() {
        const { liveSettingsStore } = await import("../db/settings.js");
        const { liveStoreManagement } = await import("../db/grocery-stores.js");
        const { liveGroceryStore } = await import("../db/grocery.js");
        return {
            settings: liveSettingsStore(),
            management: liveStoreManagement(),
            grocery: liveGroceryStore(),
        };
    }

    /** One of this store's sections, or "Unknown section." */
    async function sectionOfStore(
        householdId: string,
        storeId: string,
        sectionId: string,
    ) {
        const { SettingsInputError } = await import("../domain/settings.js");
        const section = await (
            await deps()
        ).settings.getSection(householdId, sectionId);
        if (!section || section.storeId !== storeId) {
            throw new SettingsInputError("Unknown section.");
        }
    }

    function orderOf(req: FakeRequest): {
        order: string[] | null;
        move: string;
    } {
        const raw = body(req);
        return {
            order: Array.isArray(raw.order) ? raw.order.map(String) : null,
            move: typeof raw.move === "string" ? raw.move : "",
        };
    }

    fake.fallback("POST", "/api/v1/kitchen/stores", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { createGroceryStore } = await import("../domain/settings.js");
        try {
            const made = await createGroceryStore(
                (await deps()).settings,
                member.householdId,
                String(body(req).name ?? ""),
            );
            return { status: 201, json: { id: made.id, name: made.name } };
        } catch (err) {
            return kitchenRefused(err);
        }
    });

    fake.fallback("POST", "/api/v1/kitchen/stores/reorder", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { applyOrderMove } =
            await import("../domain/grocery-sections.js");
        const { reorderStores } = await import("../domain/grocery-stores.js");
        const { order, move } = orderOf(req);
        try {
            const d = await deps();
            const current =
                order ??
                (await d.settings.listStores(member.householdId)).map(
                    (row) => row.id,
                );
            await reorderStores(
                d,
                member.householdId,
                move ? applyOrderMove(current, move) : current,
            );
        } catch (err) {
            return kitchenRefused(err);
        }
        return new Response(null, { status: 204 });
    });

    fake.fallback("PATCH", "/api/v1/kitchen/stores/{id}", async (req, p) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { renameStore } = await import("../domain/grocery-sections.js");
        try {
            const store = await renameStore(
                (await deps()).settings,
                member.householdId,
                p.id!,
                String(body(req).name ?? ""),
            );
            return {
                json: {
                    id: store.id,
                    household_id: store.householdId,
                    name: store.name,
                    sort_order: store.sortOrder,
                },
            };
        } catch (err) {
            return kitchenRefused(err);
        }
    });

    fake.fallback("DELETE", "/api/v1/kitchen/stores/{id}", async (req, p) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { SettingsInputError } = await import("../domain/settings.js");
        const { deleteStore, storeLineCount } =
            await import("../domain/grocery-stores.js");
        const mode = req.query.get("mode") ?? "";
        const moveTo = req.query.get("move_to") ?? "";
        const shownRaw = req.query.get("lines");
        try {
            const d = await deps();
            const stores = await d.settings.listStores(member.householdId);
            if (!stores.some((row) => row.id === p.id)) {
                throw new SettingsInputError("Unknown store.");
            }
            const lines = await storeLineCount(
                d.management,
                member.householdId,
                p.id!,
            );
            const shown = shownRaw === null ? null : Number(shownRaw);
            if (shown !== null && shown !== lines) {
                throw new SettingsInputError(
                    `The store changed: it now has ${lines} ${lines === 1 ? "line" : "lines"} on the list, not ${shown}. Check the choices and try again.`,
                );
            }
            if (lines > 0 && mode !== "move" && mode !== "delete") {
                throw new SettingsInputError(
                    `This store has ${lines} ${lines === 1 ? "line" : "lines"} on the list. Choose what to do with ${lines === 1 ? "it" : "them"}.`,
                );
            }
            if (mode === "move" && moveTo === "") {
                throw new SettingsInputError(
                    "Pick a store to move the lines to.",
                );
            }
            await deleteStore(d, member.householdId, p.id!, {
                moveTo: mode === "move" ? moveTo : null,
            });
        } catch (err) {
            return kitchenRefused(err);
        }
        return new Response(null, { status: 204 });
    });

    fake.fallback("PATCH", "/api/v1/kitchen/store-preferences", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { saveGroceryPreferences } =
            await import("../domain/grocery-stores.js");
        const raw = body(req);
        try {
            const saved = await saveGroceryPreferences(
                (await deps()).settings,
                member.householdId,
                {
                    ...("default_store_id" in raw
                        ? {
                              defaultStoreId:
                                  (raw.default_store_id as string | null) ??
                                  null,
                          }
                        : {}),
                    ...(typeof raw.use_usual_store === "boolean"
                        ? { useUsualStore: raw.use_usual_store }
                        : {}),
                },
            );
            return {
                json: {
                    default_store_id: saved.defaultStoreId,
                    use_usual_store: saved.useUsualStore,
                },
            };
        } catch (err) {
            return kitchenRefused(err);
        }
    });

    fake.fallback(
        "POST",
        "/api/v1/kitchen/stores/{id}/sections",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const { addSection } =
                await import("../domain/grocery-sections.js");
            try {
                const made = await addSection(
                    (await deps()).settings,
                    member.householdId,
                    p.id!,
                    String(body(req).name ?? ""),
                );
                return { status: 201, json: { id: made.id, name: made.name } };
            } catch (err) {
                return kitchenRefused(err);
            }
        },
    );

    fake.fallback(
        "POST",
        "/api/v1/kitchen/stores/{id}/sections/reorder",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const { SettingsInputError } =
                await import("../domain/settings.js");
            const { applyOrderMove, reorderSections } =
                await import("../domain/grocery-sections.js");
            const { order, move } = orderOf(req);
            try {
                const d = await deps();
                if (order === null) {
                    const stores = await d.settings.listStores(
                        member.householdId,
                    );
                    if (!stores.some((row) => row.id === p.id)) {
                        throw new SettingsInputError("Unknown store.");
                    }
                }
                const current =
                    order ??
                    (await d.settings.listSections(p.id!))
                        .filter((row) => !row.hidden && !row.isOther)
                        .map((row) => row.id);
                await reorderSections(
                    d.settings,
                    member.householdId,
                    p.id!,
                    move ? applyOrderMove(current, move) : current,
                );
            } catch (err) {
                return kitchenRefused(err);
            }
            return new Response(null, { status: 204 });
        },
    );

    fake.fallback(
        "PATCH",
        "/api/v1/kitchen/stores/{id}/sections/{sectionId}",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const { renameSection } = await import("../domain/settings.js");
            const { setSectionHidden } =
                await import("../domain/grocery-sections.js");
            const raw = body(req);
            try {
                await sectionOfStore(member.householdId, p.id!, p.sectionId!);
                const settings = (await deps()).settings;
                if (typeof raw.name === "string") {
                    await renameSection(
                        settings,
                        member.householdId,
                        p.sectionId!,
                        raw.name,
                    );
                }
                if (typeof raw.hidden === "boolean") {
                    await setSectionHidden(
                        settings,
                        member.householdId,
                        p.sectionId!,
                        raw.hidden,
                    );
                }
                return { json: { id: p.sectionId } };
            } catch (err) {
                return kitchenRefused(err);
            }
        },
    );

    fake.fallback("POST", "/api/v1/rules/stores/{id}/rules", async (req, p) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { liveRulesStore } = await import("../db/rules.js");
        const { addStoreRule } = await import("../domain/rules.js");
        try {
            const stores = await (
                await deps()
            ).settings.listStores(member.householdId);
            if (!stores.some((row) => row.id === p.id)) {
                return problem(404, "not_found", "Unknown store.");
            }
            const rule = await addStoreRule(liveRulesStore(), {
                householdId: member.householdId,
                storeId: p.id!,
                body: String(body(req).body ?? ""),
            });
            return { status: 201, json: { id: rule.id, body: rule.body } };
        } catch (err) {
            return kitchenRefused(err);
        }
    });
}

/**
 * Usuals (`/api/v1/foods`: the edit sheet, a food's products, a scan, Add a
 * usual and Remove) over the TS foods store, as the web ran them before.
 */
export function installTsBackedUsuals(fake: FakeApi): void {
    async function deps(req: FakeRequest, householdId: string) {
        const { liveFoodsStore } = await import("../db/foods.js");
        const { liveSettingsStore } = await import("../db/settings.js");
        const { liveNotifier } = await import("../db/notify.js");
        return {
            foods: liveFoodsStore(),
            stores: liveSettingsStore(),
            notify: liveNotifier(householdId, req.userId ?? ""),
        };
    }

    type Purchase = import("../domain/foods.js").UsualPurchasePatch;

    /** The store and amount keys the body sends; a key left out stays. */
    function purchaseOf(raw: Json): Purchase | undefined {
        const patch: Purchase = {};
        if ("usual_store_id" in raw) {
            patch.usualStoreId = (raw.usual_store_id as string | null) ?? null;
        }
        if ("usual_amount" in raw) {
            const amount = raw.usual_amount as {
                amount: number | null;
                unit: string | null;
            } | null;
            patch.usualAmount =
                amount == null
                    ? null
                    : {
                          amount: amount.amount ?? null,
                          unit: amount.unit ?? null,
                      };
        }
        return Object.keys(patch).length === 0 ? undefined : patch;
    }

    fake.fallback(
        "PUT",
        "/api/v1/foods/foods/{id}/usual-product",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const { setUsualProduct, setUsualSchedule, updateFood } =
                await import("../domain/foods.js");
            const { foods, stores, notify } = await deps(
                req,
                member.householdId,
            );
            const raw = body(req);
            try {
                await setUsualProduct(
                    foods,
                    member.householdId,
                    p.id!,
                    (raw.product_id as string | null) ?? null,
                    { purchase: purchaseOf(raw), stores, notify },
                );
                if (typeof raw.restock_when_low === "boolean") {
                    await setUsualSchedule(foods, member.householdId, p.id!, {
                        restockWhenLow: raw.restock_when_low,
                    });
                }
                if ("grams_per_ml" in raw || "grams_per_each" in raw) {
                    await updateFood(foods, member.householdId, p.id!, {
                        ...("grams_per_ml" in raw
                            ? { gramsPerMl: raw.grams_per_ml as number | null }
                            : {}),
                        ...("grams_per_each" in raw
                            ? {
                                  gramsPerEach: raw.grams_per_each as
                                      number | null,
                              }
                            : {}),
                    });
                }
                return { status: 200, json: {} };
            } catch (err) {
                return kitchenRefused(err);
            }
        },
    );

    fake.fallback(
        "POST",
        "/api/v1/foods/foods/{id}/products",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const {
                addProduct,
                createProduct,
                findFoodById,
                findOrCreateFoodByBarcode,
                FoodsInputError,
            } = await import("../domain/foods.js");
            const { fridgeBarcodeLookup } =
                await import("../web/routes/fridge.js");
            const { foods, notify } = await deps(req, member.householdId);
            const raw = body(req);
            const householdId = member.householdId;
            try {
                const plain = await findFoodById(foods, householdId, p.id!);
                const typed = raw.new_product as Json | undefined;
                if (typed) {
                    const n = (key: string) =>
                        (typed[key] as number | null | undefined) ?? null;
                    const made = await createProduct(
                        foods,
                        householdId,
                        p.id!,
                        {
                            name: String(typed.name ?? ""),
                            brand: String(typed.brand ?? ""),
                            gramsPerEach: n("grams_per_each"),
                            gramsPerMl: n("grams_per_ml"),
                            calories: n("calories"),
                            proteinG: n("protein_g"),
                            carbsG: n("carbs_g"),
                            fatG: n("fat_g"),
                            fiberG: n("fiber_g"),
                            sugarG: n("sugar_g"),
                            alcoholG: n("alcohol_g"),
                            caffeineMg: n("caffeine_mg"),
                            allergens: (typed.allergens as string[]) ?? [],
                            makeUsual: !plain.usualProductId,
                            notify,
                        },
                    );
                    return {
                        status: 201,
                        json: {
                            product_id: made.id,
                            made_usual: !plain.usualProductId,
                        },
                    };
                }
                const pickedId = raw.product_id as string | undefined;
                const barcode = raw.barcode as string | undefined;
                const picked = pickedId
                    ? await findFoodById(foods, householdId, pickedId)
                    : barcode
                      ? await findOrCreateFoodByBarcode(
                            foods,
                            householdId,
                            barcode,
                            (code) => fridgeBarcodeLookup(code, householdId),
                        )
                      : null;
                if (!picked) {
                    throw new FoodsInputError("Pick a food or scan a barcode.");
                }
                await addProduct(foods, householdId, p.id!, picked.id, {
                    notify,
                });
                return {
                    status: 201,
                    json: {
                        product_id: picked.id,
                        made_usual: !plain.usualProductId,
                    },
                };
            } catch (err) {
                return kitchenRefused(err);
            }
        },
    );

    fake.fallback(
        "DELETE",
        "/api/v1/foods/foods/{id}/products/{productId}",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const { removeProduct } = await import("../domain/foods.js");
            const { foods } = await deps(req, member.householdId);
            try {
                await removeProduct(
                    foods,
                    member.householdId,
                    p.id!,
                    p.productId!,
                );
                return new Response(null, { status: 204 });
            } catch (err) {
                return kitchenRefused(err);
            }
        },
    );

    fake.fallback(
        "PUT",
        "/api/v1/foods/foods/{id}/restock-schedule",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const { setUsualSchedule } = await import("../domain/foods.js");
            const { foods } = await deps(req, member.householdId);
            const raw = body(req);
            try {
                await setUsualSchedule(foods, member.householdId, p.id!, {
                    restockSchedule: (raw.restock_schedule as string) ?? null,
                    restockEveryWeeks:
                        (raw.restock_every_weeks as string | null) ?? null,
                    restockPaused: raw.restock_paused === true,
                    restockLowLevel:
                        (raw.restock_low_level as string | null) ?? null,
                });
                return { status: 200, json: {} };
            } catch (err) {
                return kitchenRefused(err);
            }
        },
    );

    // Settings › Saved's edit, as the web ran it: checked whole, then linked,
    // given its usual and saved.
    fake.fallback("PATCH", "/api/v1/foods/foods/{id}", async (req, p) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const {
            buildFoodUpdate,
            linkProduct,
            parseUsualPurchase,
            setUsualProduct,
            updateFood,
        } = await import("../domain/foods.js");
        const { foods, stores, notify } = await deps(req, member.householdId);
        const raw = body(req);
        const camel: Record<string, string> = {
            name: "name",
            brand: "brand",
            aliases: "aliases",
            default_unit: "defaultUnit",
            grams_per_each: "gramsPerEach",
            grams_per_ml: "gramsPerMl",
            calories: "calories",
            protein_g: "proteinG",
            carbs_g: "carbsG",
            fat_g: "fatG",
            fiber_g: "fiberG",
            sugar_g: "sugarG",
            alcohol_g: "alcoholG",
            caffeine_mg: "caffeineMg",
            allergens: "allergens",
            archived: "archived",
        };
        const patch: Record<string, unknown> = {};
        for (const [key, name] of Object.entries(camel)) {
            if (key in raw) patch[name] = raw[key];
        }
        const householdId = member.householdId;
        try {
            const purchase = purchaseOf(raw);
            if (purchase) {
                await parseUsualPurchase(householdId, purchase, stores);
                Object.assign(patch, purchase);
            }
            await buildFoodUpdate(foods, householdId, p.id!, patch as never, {
                stores,
            });
            if ("generic_food_id" in raw) {
                await linkProduct(
                    foods,
                    householdId,
                    p.id!,
                    (raw.generic_food_id as string | null) ?? null,
                    { notify },
                );
            }
            if ("usual_product_id" in raw) {
                await setUsualProduct(
                    foods,
                    householdId,
                    p.id!,
                    (raw.usual_product_id as string | null) ?? null,
                    { stores, notify },
                );
            }
            await updateFood(foods, householdId, p.id!, patch as never, {
                stores,
            });
            return { json: {} };
        } catch (err) {
            return kitchenRefused(err);
        }
    });

    fake.fallback("POST", "/api/v1/foods/merges", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { mergeLiveFoods } = await import("../db/foods.js");
        const { foods } = await deps(req, member.householdId);
        const raw = body(req);
        try {
            const kept = await mergeLiveFoods(
                member.householdId,
                String(raw.keep_id ?? ""),
                String(raw.drop_id ?? ""),
                foods,
            );
            return { json: { id: kept.id } };
        } catch (err) {
            return kitchenRefused(err);
        }
    });

    fake.fallback("GET", "/api/v1/foods/matches", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { searchFoodCatalog } = await import("../domain/foods.js");
        const { searchFoodsByName } = await import("../food-search.js");
        const query = (req.query.get("q") ?? "").trim();
        if (!query) return { json: { foods: [] } };
        let offHits: Awaited<ReturnType<typeof searchFoodsByName>> = [];
        try {
            offHits = await searchFoodsByName(query, [], {
                householdId: member.householdId,
            });
        } catch {
            offHits = [];
        }
        const { foods } = await deps(req, member.householdId);
        return {
            json: {
                foods: await searchFoodCatalog(
                    foods,
                    member.householdId,
                    query,
                    offHits,
                ),
            },
        };
    });

    fake.fallback("POST", "/api/v1/foods/scans", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { findOrCreateFoodByBarcodeResult } =
            await import("../domain/foods.js");
        const { lookupBarcode, normalizeBarcode } = await import("../foods.js");
        const { foods } = await deps(req, member.householdId);
        const householdId = member.householdId;
        const raw = String(body(req).barcode ?? "");
        const out = (
            kind: "invalid" | "miss" | "found",
            code: string,
            extra: Json = {},
        ) => ({
            status: 200,
            json: {
                kind,
                code,
                product_id: null,
                lookup_failed: false,
                paused: false,
                ...extra,
            },
        });
        try {
            const code = normalizeBarcode(raw);
            if (!code) return out("invalid", raw);
            const knownId = await foods.getBarcodeFoodId(householdId, code);
            const known = knownId
                ? await foods.getFood(householdId, knownId)
                : null;
            if (known && !known.archivedAt) {
                return out("found", code, { product_id: known.id });
            }
            let hit;
            const notice: { message: string | null } = { message: null };
            try {
                hit = await lookupBarcode(code, { householdId, notice });
            } catch {
                return out("miss", code, { lookup_failed: true });
            }
            if (hit == null) {
                return out("miss", code, { paused: notice.message != null });
            }
            const { food } = await findOrCreateFoodByBarcodeResult(
                foods,
                householdId,
                code,
                async () => hit,
                { nameMatch: false },
            );
            return out("found", code, { product_id: food.id });
        } catch (err) {
            return kitchenRefused(err);
        }
    });

    fake.fallback("POST", "/api/v1/foods/usuals", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { addUsualByHand, addUsualFromProduct } =
            await import("../domain/usual-add.js");
        const { foods, stores, notify } = await deps(req, member.householdId);
        const raw = body(req);
        const createdBy = req.userId ?? null;
        try {
            const product = raw.from_product as Json | undefined;
            const typed = raw.by_hand as Json | undefined;
            let food;
            if (product) {
                food = await addUsualFromProduct(foods, member.householdId, {
                    productId: String(product.product_id),
                    foodId: (product.food_id as string | null) ?? null,
                    newFoodName:
                        (product.new_food_name as string | null) ?? null,
                    newFood: product.new_food === true,
                    purchase: purchaseOf(product),
                    stores,
                    createdBy,
                    notify,
                });
            } else if (typed) {
                const basis = String(typed.basis ?? "") as Parameters<
                    typeof addUsualByHand
                >[2]["basis"];
                const text = (key: string) => String(typed[key] ?? "");
                food = await addUsualByHand(foods, member.householdId, {
                    name: text("name"),
                    basis,
                    serving:
                        typed.serving_amount == null &&
                        typed.serving_unit == null
                            ? null
                            : {
                                  amount: text("serving_amount"),
                                  unit: text("serving_unit"),
                              },
                    calories: text("calories"),
                    proteinG: text("protein_g"),
                    carbsG: text("carbs_g"),
                    fatG: text("fat_g"),
                    barcode: (typed.barcode as string | null) ?? null,
                    purchase: purchaseOf(typed),
                    stores,
                    createdBy,
                    notify,
                });
            } else {
                return problem(422, "invalid_input", "Pick a way to add it.");
            }
            return { status: 201, json: { food_id: food.id } };
        } catch (err) {
            return kitchenRefused(err);
        }
    });

    fake.fallback("DELETE", "/api/v1/foods/usuals/{id}", async (req, p) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { removeUsual } = await import("../domain/usual-add.js");
        const { foods } = await deps(req, member.householdId);
        try {
            await removeUsual(foods, member.householdId, p.id!);
            return new Response(null, { status: 204 });
        } catch (err) {
            return kitchenRefused(err);
        }
    });
}

/**
 * The product page, the barcode pages, Possible duplicates and Saved bulk
 * delete (P16): the bodies the web routes ran before they moved to the api.
 */
export function installTsBackedFoodPages(fake: FakeApi): void {
    /** `loadProductScoreSection` as the web ran it, in the api's wire shape. */
    async function productPageScore(
        householdId: string,
        food: Food,
        viewerUserId: string,
    ): Promise<Json | null> {
        const { liveScoreSettingsStore } =
            await import("../db/score-settings.js");
        const { scoreSettingsForViewer } =
            await import("../domain/score-settings.js");
        const screen = await import("../domain/product-screen.js");
        const { getProfile } = await import("../db/profiles.js");
        const { getGoalsForRange, getMealsByDate } =
            await import("../db/nutrition.js");
        const { productCheckRemainingForDay } =
            await import("../domain/product-check-today.js");
        const { todayDayTotals } = await import("../domain/today.js");
        const { todayInTz, validateTz } = await import("../domain/tz.js");
        const { listHouseholdMembers } = await import("../db/household.js");
        const { liveRulesStore } = await import("../db/rules.js");
        const { productMemberReasonShort } =
            await import("../copy/product-member-reason.js");
        const { SCORE_PRESET_LABELS, DEFAULT_SCORE_PRESET } =
            await import("../domain/product-score.js");
        const scoreSettings = liveScoreSettingsStore();
        const viewer = await scoreSettingsForViewer(
            scoreSettings,
            householdId,
            viewerUserId,
        );
        const scored = screen.scoredFoodProduct(food, viewer.weights);
        if (scored == null) return null;
        const profile = await getProfile(viewerUserId);
        const rawTz = profile?.timezone;
        const tz = rawTz && validateTz(rawTz) ? rawTz : "UTC";
        const today = todayInTz(tz);
        const [dayMeals, goalsRange] = await Promise.all([
            getMealsByDate(viewerUserId, today, tz),
            getGoalsForRange(viewerUserId, today, today),
        ]);
        const remaining = productCheckRemainingForDay(
            goalsRange.forDate(today),
            todayDayTotals(dayMeals, 0),
            profile?.alcohol_tracking_enabled ?? false,
        );
        const rules = liveRulesStore();
        const members = await Promise.all(
            (await listHouseholdMembers(householdId)).map(async (m) => {
                const [allergens, dislikes, switches] = await Promise.all([
                    rules.listAllergens(householdId, m.userId),
                    rules.listDislikes(householdId, m.userId),
                    scoreSettings.getMember(householdId, m.userId),
                ]);
                return {
                    warnTraces: switches?.warnTraces ?? true,
                    compareGoals: switches?.compareGoals ?? true,
                    id: m.userId,
                    name: m.displayName,
                    allergens: allergens.map((row) => row.allergen) as never[],
                    dislikes: dislikes.map((row) => row.displayName),
                };
            }),
        );
        const notices = screen.memberChecksForProduct(
            screen.productCheckFromFood(food),
            members,
            (m) => (m.id === viewerUserId ? { remaining } : { remaining: {} }),
        );
        return {
            found: true,
            product: {
                food_id: food.id,
                barcode: null,
                name: food.name,
                brand: food.brand,
            },
            score: scored.score,
            label: scored.label,
            preset: viewer.preset ?? DEFAULT_SCORE_PRESET,
            preset_label:
                SCORE_PRESET_LABELS[viewer.preset ?? DEFAULT_SCORE_PRESET],
            breakdown: scored.breakdown.map((row) => ({ ...row })),
            parts_used: scored.partsUsed,
            parts_total: scored.partsTotal,
            missing: scored.missing,
            info_rows: [],
            checks: members.map((m) => {
                const own = notices.get(m.id) ?? [];
                return {
                    user_id: m.id,
                    name: m.name,
                    notices: [],
                    verdict: screen.memberProductVerdict(own),
                    reason: "",
                    short_reason:
                        own.length === 0 ? "" : productMemberReasonShort(own),
                };
            }),
        };
    }

    fake.fallback(
        "GET",
        "/api/v1/foods/foods/{id}/product-page",
        async (req, p) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const { liveFoodsStore } = await import("../db/foods.js");
            const foods = liveFoodsStore();
            const food = await foods.getFood(member.householdId, p.id!);
            if (!food || food.archivedAt) return problem(404, "not_found");
            const plain = food.genericFoodId
                ? await foods.getFood(member.householdId, food.genericFoodId)
                : null;
            return {
                json: {
                    food: foodRowOut(food),
                    plain:
                        plain && !plain.archivedAt ? foodRowOut(plain) : null,
                    barcodes: await foods.listBarcodes(
                        member.householdId,
                        food.id,
                    ),
                    score: await productPageScore(
                        member.householdId,
                        food,
                        member.userId,
                    ),
                },
            };
        },
    );

    const BAD_BARCODE = () =>
        problem(422, "invalid_input", "Enter 8–14 digits.", {
            field: "barcode",
        });

    fake.fallback("POST", "/api/v1/foods/barcode-opens", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { lookupBarcode, normalizeBarcode } = await import("../foods.js");
        const normalized = normalizeBarcode(String(body(req).barcode ?? ""));
        if (!normalized) return BAD_BARCODE();
        const answer = (outcome: string, extra: Json = {}) => ({
            json: {
                outcome,
                barcode: normalized,
                food_id: null,
                error: null,
                ...extra,
            },
        });
        let hit;
        try {
            hit = await lookupBarcode(normalized, {
                householdId: member.householdId,
            });
        } catch (err) {
            return answer("lookup_failed", {
                error:
                    err instanceof Error
                        ? err.message
                        : "Could not look up this barcode.",
            });
        }
        if (hit == null) return answer("unknown");
        const { liveFoodsStore } = await import("../db/foods.js");
        const { findOrCreateFoodByBarcodeResult } =
            await import("../domain/foods.js");
        const { food } = await findOrCreateFoodByBarcodeResult(
            liveFoodsStore(),
            member.householdId,
            normalized,
            (code) => lookupBarcode(code, { householdId: member.householdId }),
        );
        return answer("food", { food_id: food.id });
    });

    fake.fallback("POST", "/api/v1/foods/barcode-foods", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { normalizeBarcode } = await import("../foods.js");
        const raw = body(req);
        const normalized = normalizeBarcode(String(raw.barcode ?? ""));
        if (!normalized) return BAD_BARCODE();
        const { liveFoodsStore } = await import("../db/foods.js");
        const { findOrCreateManualFood } = await import("../domain/foods.js");
        const foods = liveFoodsStore();
        const existing = await foods.getBarcodeFoodId(
            member.householdId,
            normalized,
        );
        if (existing) {
            return { json: { food_id: existing, barcode: normalized } };
        }
        try {
            const food = await findOrCreateManualFood(
                foods,
                member.householdId,
                "food",
                String(raw.name ?? ""),
            );
            await foods.setBarcode(member.householdId, normalized, food.id);
            return { json: { food_id: food.id, barcode: normalized } };
        } catch (err) {
            return kitchenRefused(err);
        }
    });

    fake.fallback("GET", "/api/v1/foods/possible-duplicates", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { liveFoodsStore } = await import("../db/foods.js");
        const { loadViewerNotices } = await import("../web/attention.js");
        const refCounts = await liveFoodsStore().countFoodRefs(
            member.householdId,
        );
        const notices = await loadViewerNotices(member, { refCounts });
        return {
            json: {
                pairs: notices.possibleDuplicatePairs.map((pair) => ({
                    subject: foodRowOut(pair.subject),
                    related: foodRowOut(pair.related),
                    rule: pair.rule,
                })),
                ref_counts: Object.fromEntries(refCounts),
            },
        };
    });

    fake.fallback(
        "POST",
        "/api/v1/notices/possible-duplicates/keep-separate",
        async (req) => {
            const member = await memberOr403(req);
            if (!member) return problem(403, "no_household");
            const { liveFoodsStore } = await import("../db/foods.js");
            const { liveFridgeStore } = await import("../db/fridge.js");
            const { liveRecipesStore } = await import("../db/recipes.js");
            const { liveNoticeDismissalsStore } =
                await import("../db/notice-dismissals.js");
            const { liveGroceryStore } = await import("../db/grocery.js");
            const { householdToday } = await import("../db/restock.js");
            const { dismissNotice } = await import("../domain/notices-for.js");
            const raw = body(req);
            try {
                await dismissNotice(
                    {
                        foods: liveFoodsStore(),
                        fridge: liveFridgeStore(),
                        recipes: liveRecipesStore(),
                        dismissals: liveNoticeDismissalsStore(),
                        grocery: liveGroceryStore(),
                    },
                    member.householdId,
                    member.userId,
                    {
                        code: "food.possible_duplicate",
                        subjectKind: "food",
                        subjectId: String(raw.subject_id ?? ""),
                        relatedId: String(raw.related_id ?? ""),
                    },
                    { today: await householdToday(member.householdId) },
                );
                return { status: 204 };
            } catch (err) {
                const message = err instanceof Error ? err.message : "";
                return problem(422, "invalid_input", message);
            }
        },
    );

    fake.fallback("POST", "/api/v1/foods/pair-merges", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { mergeLiveFoodPair } = await import("../db/foods.js");
        const raw = body(req);
        try {
            const kept = await mergeLiveFoodPair(member.householdId, {
                keepId: String(raw.keep_id ?? ""),
                dropId: String(raw.drop_id ?? ""),
                picks: (raw.picks ?? {}) as Record<string, string>,
            });
            return { json: { id: kept.id } };
        } catch (err) {
            return kitchenRefused(err);
        }
    });

    fake.fallback("POST", "/api/v1/foods/saved-archives", async (req) => {
        const member = await memberOr403(req);
        if (!member) return problem(403, "no_household");
        const { parseBulkIds } = await import("../domain/bulk.js");
        const { bulkDeleteSavedItems } = await import("../db/bulk.js");
        const { can } = await import("../domain/permissions.js");
        const sent = body(req);
        // With `recipe_ids` the recipes go in the same transaction; a recipe
        // the member may not delete refuses the batch as 422 (the api's words).
        const withRecipes = sent.recipe_ids != null;
        try {
            const foodIds = sent.food_ids as unknown[] | undefined;
            return {
                json: await bulkDeleteSavedItems({
                    householdId: member.householdId,
                    foodIds:
                        withRecipes && (foodIds?.length ?? 0) === 0
                            ? []
                            : parseBulkIds(foodIds),
                    recipeIds: withRecipes ? parseBulkIds(sent.recipe_ids) : [],
                    actor: {
                        userId: member.userId,
                        isOwner: can(member, "recipe.delete_any").ok,
                    },
                }),
            };
        } catch (err) {
            if (
                err instanceof Error &&
                err.constructor.name === "RecipeForbiddenError"
            ) {
                return problem(422, "invalid_input", err.message);
            }
            return kitchenRefused(err);
        }
    });
}
