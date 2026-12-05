// The api's recipe, plan and share-link answers (`/api/v1/recipes`) over the TS
// stores, for the web's tests while those stores still exist (P17-P18). Each
// write runs the TS function the web route ran before it moved to the api, so a
// memory or db test keeps its data and its ledger; a TS refusal answers as the
// api's would (422 with the sentence, 409 with the similar foods or a draft, 403
// for a role, 404 for an unknown id). The real api is held to the same contract
// by its own suite, `real-api-recipes.db.test.ts` and the page goldens.
// Every import is dynamic, so a test's `mock.module` applies.
import type { ApiSchemas } from "@foodable/contract";
import type { HouseholdMember } from "../household.js";
import type { PlanRule, RecipePlan } from "../domain/plan.js";
import type { RecipeImport } from "../domain/recipe-import.js";
import type { RecipeVariantOverride } from "../domain/recipe-variants.js";
import type {
    Recipe,
    RecipeIngredient,
    RecipePortion,
} from "../domain/recipes.js";
import type { ShareLink } from "../domain/sharing.js";
import { problem, type FakeApi, type FakeRequest } from "./fake-api.js";
import { caller } from "./ts-backed-api.js";
import { kitchenRefused } from "./ts-backed-kitchen.js";

type Json = Record<string, unknown>;
type Answer = Response | { status?: number; json?: unknown };

function body(req: FakeRequest): Json {
    return (req.body as Json | undefined) ?? {};
}

const DRAFT_REFUSAL = "That recipe is a draft; save it first.";

/** The TS recipe refusals the api answers as 422 with the sentence. */
const RECIPE_REFUSALS = new Set([
    "RecipeInputError",
    "RecipeEditBreaksCheckError",
    "PlanInputError",
    "PlanRepeatOverlapError",
    "ShareLinkInputError",
]);

/** A TS refusal as the api's problem. */
async function refused(err: unknown): Promise<Response> {
    if (!(err instanceof Error)) return problem(500, "internal");
    const name = err.constructor.name;
    if (name === "RecipeForbiddenError") {
        return problem(403, "forbidden", err.message);
    }
    if (name === "RecipeUnverifiedError") {
        return problem(409, "conflict", DRAFT_REFUSAL);
    }
    if (RECIPE_REFUSALS.has(name)) {
        return problem(422, "invalid_input", err.message);
    }
    return kitchenRefused(err);
}

async function member(req: FakeRequest): Promise<HouseholdMember | null> {
    return (await caller(req)) ?? null;
}

/** The api's gate for `action` (`require_action`): 403 with the role's reason. */
async function gate(
    who: HouseholdMember,
    action: string,
): Promise<Response | null> {
    const { can } = await import("../domain/permissions.js");
    const allowed = can(who, action as Parameters<typeof can>[1]);
    return allowed.ok ? null : problem(403, "forbidden", allowed.reason);
}

// ---- wire rows

function recipeRow(r: Recipe): ApiSchemas["RecipeRow"] {
    return {
        id: r.id,
        household_id: r.householdId,
        creator_id: r.creatorId,
        name: r.name,
        yield_portions: r.yieldPortions,
        instructions: r.instructions,
        source_url: r.sourceUrl,
        tags: r.tags,
        notes: r.notes,
        prep_minutes: r.prepMinutes,
        cook_minutes: r.cookMinutes,
        verification: r.verification,
        draft_expires_at: r.draftExpiresAt ?? null,
        updated_at: r.updatedAt,
    };
}

function ingredientRow(i: RecipeIngredient): ApiSchemas["IngredientRow"] {
    return {
        id: i.id,
        household_id: i.householdId,
        recipe_id: i.recipeId,
        display_name: i.displayName,
        quantity: i.quantity
            ? { amount: i.quantity.amount, unit: i.quantity.unit }
            : null,
        food_id: i.foodId,
        sort_order: i.sortOrder,
        note: i.note,
    };
}

function ingredientOut(i: RecipeIngredient): ApiSchemas["IngredientOut"] {
    return {
        id: i.id,
        recipe_id: i.recipeId,
        display_name: i.displayName,
        quantity: i.quantity
            ? { amount: i.quantity.amount, unit: i.quantity.unit }
            : null,
        food_id: i.foodId,
        sort_order: i.sortOrder,
        note: i.note,
    };
}

function overrideRow(o: RecipeVariantOverride): ApiSchemas["OverrideRow"] {
    return {
        id: o.id,
        household_id: o.householdId,
        recipe_id: o.recipeId,
        user_id: o.userId,
        ingredient_id: o.ingredientId,
        action: o.action,
        amount: o.amount,
        unit: o.unit,
        food_id: o.foodId,
        display_name: o.displayName,
        created_at: o.createdAt,
        updated_at: o.updatedAt,
    };
}

function portionRow(p: RecipePortion): ApiSchemas["PortionRow"] {
    return {
        recipe_id: p.recipeId,
        household_id: p.householdId,
        user_id: p.userId,
        portion_count: p.portionCount,
    };
}

function importRow(i: RecipeImport): ApiSchemas["ImportRow"] {
    return {
        recipe_id: i.recipeId,
        household_id: i.householdId,
        source_kind: i.sourceKind,
        source_url: i.sourceUrl,
        source_text: i.sourceText,
        source_text_origin: i.sourceTextOrigin,
        transcript: i.transcript,
        credit: i.credit,
        unresolved_lines: i.unresolvedLines,
        problems: i.problems.map((p) => ({
            code: p.code,
            message: p.message,
            ingredient_id: p.ingredientId,
            line: p.line,
        })),
        dismissed_mentions: i.dismissedMentions,
        imported_at: i.importedAt,
    } as ApiSchemas["ImportRow"];
}

/** Every saved portion of `recipeIds` (the TS store reads one at a time). */
async function portionsOf(
    householdId: string,
    recipeIds: readonly string[],
): Promise<RecipePortion[]> {
    const { liveRecipesStore } = await import("../db/recipes.js");
    const { listHouseholdMembers } = await import("../db/household.js");
    const store = liveRecipesStore();
    const members = await listHouseholdMembers(householdId);
    const out: RecipePortion[] = [];
    for (const recipeId of recipeIds) {
        for (const m of members) {
            const p = await store.getPortion(householdId, recipeId, m.userId);
            if (p) out.push(p);
        }
    }
    return out;
}

/** `/recipe-rows`: the household's recipes (saved by name, then drafts), or one. */
async function recipeRows(
    householdId: string,
    userId: string,
    recipeId: string | null,
    ingredients: boolean,
): Promise<ApiSchemas["RecipeRows"]> {
    const { liveRecipesStore, liveRecipeVariantsStore } =
        await import("../db/recipes.js");
    const store = liveRecipesStore();
    let recipes: Recipe[];
    if (recipeId !== null) {
        const one = /^[0-9a-f-]{36}$/i.test(recipeId)
            ? await store.getRecipe(householdId, recipeId)
            : null;
        recipes = one ? [one] : [];
    } else {
        recipes = [
            ...(await store.listRecipes(householdId)),
            ...(await store.listDraftRecipes(householdId)),
        ];
    }
    const ids = recipes.map((r) => r.id);
    const rows =
        !ingredients || ids.length === 0
            ? []
            : recipeId !== null
              ? await store.listIngredients(householdId, recipeId)
              : await store.listIngredientsForHousehold(householdId);
    const overrides =
        ids.length === 0
            ? []
            : await liveRecipeVariantsStore().listOverridesForRecipes(
                  householdId,
                  ids,
              );
    const imports = (await store.listImports(householdId)).filter((i) =>
        ids.includes(i.recipeId),
    );
    return {
        recipes: recipes.map(recipeRow),
        ingredients: rows.map(ingredientRow),
        overrides: overrides.map(overrideRow),
        portions: (await portionsOf(householdId, ids)).map(portionRow),
        imports: imports.map(importRow),
        favourite_ids: await store.listFavourites(householdId, userId),
    };
}

function planRow(p: RecipePlan): ApiSchemas["PlanRow"] {
    return {
        id: p.id,
        household_id: p.householdId,
        recipe_id: p.recipeId,
        date: p.date,
        slot: p.slot,
        servings: p.servings,
        member_ids: p.memberIds ?? [],
        created_by: p.createdBy ?? null,
        created_at: p.createdAt,
        rule_id: p.ruleId ?? null,
    } as ApiSchemas["PlanRow"];
}

function ruleRow(r: PlanRule): ApiSchemas["PlanRuleRow"] {
    return {
        id: r.id,
        household_id: r.householdId,
        recipe_id: r.recipeId,
        slot: r.slot,
        servings: r.servings,
        starts_on: r.startsOn,
        repeat: r.repeat,
        days: r.days,
        ends_on: r.endsOn,
        skipped_on: r.skippedOn,
        member_ids: r.memberIds ?? [],
        created_by: r.createdBy,
        created_at: r.createdAt,
    } as ApiSchemas["PlanRuleRow"];
}

/** `/plan-rows`: `days` days from the household's today, the repeats they name. */
async function planRows(
    householdId: string,
    days: number,
    versions: boolean,
): Promise<ApiSchemas["PlanRows"]> {
    const { liveRecipePlansStore } = await import("../db/plans.js");
    const { liveRecipeVariantsStore } = await import("../db/recipes.js");
    const { householdClock } = await import("../db/restock.js");
    const { addPlanDays } = await import("../domain/plan-week.js");
    const clock = await householdClock(householdId);
    const store = liveRecipePlansStore();
    const plans = await store.listPlans(
        householdId,
        clock.today,
        addPlanDays(clock.today, days - 1),
    );
    const rules: PlanRule[] = [];
    for (const id of new Set(plans.flatMap((p) => p.ruleId ?? []))) {
        const rule = await store.getRule(householdId, id);
        if (rule) rules.push(rule);
    }
    const named = [
        ...new Set(
            plans.filter((p) => p.memberIds?.length).map((p) => p.recipeId),
        ),
    ];
    const overrides =
        versions && named.length > 0
            ? await liveRecipeVariantsStore().listOverridesForRecipes(
                  householdId,
                  named,
              )
            : [];
    const portions =
        versions && named.length > 0
            ? await portionsOf(householdId, named)
            : [];
    return {
        today: clock.today,
        timezone: clock.timezone,
        plans: plans.map(planRow),
        rules: rules.map(ruleRow),
        overrides: overrides.map(overrideRow),
        portions: portions.map(portionRow),
    };
}

async function planOut(p: RecipePlan): Promise<ApiSchemas["PlanOut"]> {
    const { liveRecipesStore } = await import("../db/recipes.js");
    const recipe = await liveRecipesStore().getRecipe(
        p.householdId,
        p.recipeId,
    );
    return {
        plan_id: p.id,
        recipe_id: p.recipeId,
        recipe_name: recipe?.name ?? "a recipe",
        date: p.date,
        slot: p.slot,
        servings: p.servings,
        repeats: Boolean(p.ruleId),
        member_ids: p.memberIds ?? [],
    };
}

function shareLinkOut(l: ShareLink): ApiSchemas["ShareLinkOut"] {
    return {
        id: l.id,
        kind: l.kind,
        target_id: l.targetId,
        created_by: l.createdBy,
        created_at: l.createdAt,
        expires_at: l.expiresAt,
        revoked_at: l.revokedAt,
    };
}

/** `mcp-share-links` as the TS flags evaluate it for `who`. */
async function shareLinksOn(who: HouseholdMember): Promise<boolean> {
    const { buildFlagContext } = await import("../flags.js");
    const { isViewerFlagOn, loadViewerFlags } =
        await import("../viewer-flags.js");
    const flags = await loadViewerFlags(
        buildFlagContext({
            auth: { kind: "user", userId: who.userId },
            member: who,
        }),
    );
    return isViewerFlagOn(flags, "mcp-share-links");
}

/** A recipe of the household, or the api's 404. */
async function recipeOr404(
    who: HouseholdMember,
    id: string,
): Promise<Recipe | Response> {
    const { liveRecipesStore } = await import("../db/recipes.js");
    if (!/^[0-9a-f-]{36}$/i.test(id)) return problem(404, "not_found");
    const recipe = await liveRecipesStore().getRecipe(who.householdId, id);
    return recipe ?? problem(404, "not_found");
}

/** The sheet's food as the TS line functions take it. */
function lineFood(
    b: Json,
): { foodId: string } | { name: string; onSimilar: "create" | "ask" } | null {
    if (typeof b.food_id === "string" && b.food_id !== "") {
        return { foodId: b.food_id };
    }
    const name = typeof b.name === "string" ? b.name.trim() : "";
    return name
        ? { name, onSimilar: b.new_food === true ? "create" : "ask" }
        : null;
}

async function rememberAlias(
    householdId: string,
    alias: unknown,
    foodId: string | null,
): Promise<void> {
    if (!foodId || typeof alias !== "string" || alias === "") return;
    const { liveFoodsStore } = await import("../db/foods.js");
    const { rememberAliasIfRequested } = await import("../web/form.js");
    await rememberAliasIfRequested(
        liveFoodsStore(),
        householdId,
        { remember_alias: "1", alias_name: alias },
        foodId,
    );
}

function wrap(
    handler: (req: FakeRequest, p: Record<string, string>) => Promise<Answer>,
) {
    return async (req: FakeRequest, p: Record<string, string>) => {
        try {
            return await handler(req, p);
        } catch (err) {
            return refused(err);
        }
    };
}

export function installTsBackedRecipes(fake: FakeApi): void {
    const R = "/api/v1/recipes";

    // ---- the rows the pages lay out
    fake.fallback(
        "GET",
        `${R}/recipe-rows`,
        wrap(async (req) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            return {
                json: await recipeRows(
                    who.householdId,
                    who.userId,
                    req.query.get("recipe_id"),
                    req.query.get("ingredients") !== "false",
                ),
            };
        }),
    );
    fake.fallback(
        "GET",
        `${R}/plan-rows`,
        wrap(async (req) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const days = Number(req.query.get("days") ?? "7");
            if (!Number.isInteger(days) || days < 1 || days > 57) {
                return problem(422, "invalid_input", "Ask for 1 to 57 days.");
            }
            return {
                json: await planRows(
                    who.householdId,
                    days,
                    req.query.get("versions") !== "false",
                ),
            };
        }),
    );

    // ---- the star, the grocery list, the step mentions
    fake.fallback(
        "PUT",
        `${R}/recipes/{id}/favourites/me`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const recipe = await recipeOr404(who, p.id!);
            if (recipe instanceof Response) return recipe;
            const { isRecipeDraft } = await import("../domain/recipes.js");
            if (isRecipeDraft(recipe)) {
                return problem(409, "conflict", DRAFT_REFUSAL);
            }
            const { liveRecipesStore } = await import("../db/recipes.js");
            const found = await liveRecipesStore().setFavourite(
                who.householdId,
                who.userId,
                recipe.id,
                body(req).on === true,
            );
            return found ? { status: 204 } : problem(404, "not_found");
        }),
    );
    fake.fallback(
        "POST",
        `${R}/recipes/{id}/foods/{food_id}/grocery`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const recipe = await recipeOr404(who, p.id!);
            if (recipe instanceof Response) return recipe;
            const { isRecipeDraft } = await import("../domain/recipes.js");
            if (isRecipeDraft(recipe)) {
                return problem(409, "conflict", DRAFT_REFUSAL);
            }
            const { liveRecipesStore } = await import("../db/recipes.js");
            const rows = await liveRecipesStore().listIngredients(
                who.householdId,
                recipe.id,
            );
            if (!rows.some((row) => row.foodId === p.food_id)) {
                return problem(404, "not_found");
            }
            const { liveGroceryStore } = await import("../db/grocery.js");
            const { liveSettingsStore } = await import("../db/settings.js");
            const { liveFoodsStore } = await import("../db/foods.js");
            const { addGroceryFoodById } = await import("../domain/grocery.js");
            const added = (await addGroceryFoodById(
                liveGroceryStore(),
                liveSettingsStore(),
                liveFoodsStore(),
                {
                    householdId: who.householdId,
                    foodId: p.food_id!,
                    reuseListed: true,
                },
            )) as unknown as {
                line?: { id: string; storeId: string };
                id?: string;
                storeId?: string;
                alreadyOnList?: boolean;
            };
            const line = added.line ?? {
                id: added.id ?? "",
                storeId: added.storeId ?? "",
            };
            return {
                json: {
                    line_id: line.id,
                    store_id: line.storeId,
                    already_on_list: added.alreadyOnList === true,
                },
            };
        }),
    );
    for (const [path, run] of [
        ["mention-ingredients", "addMentionedIngredient"],
        ["mention-dismissals", "dismissFlaggedMention"],
    ] as const) {
        fake.fallback(
            "POST",
            `${R}/recipes/{id}/${path}`,
            wrap(async (req, p) => {
                const who = await member(req);
                if (!who) return problem(403, "no_household");
                const recipe = await recipeOr404(who, p.id!);
                if (recipe instanceof Response) return recipe;
                const mentions =
                    await import("../domain/recipe-mentions-check.js");
                const { liveRecipesStore } = await import("../db/recipes.js");
                const { liveFoodsStore } = await import("../db/foods.js");
                await mentions[run](
                    { recipes: liveRecipesStore(), foods: liveFoodsStore() },
                    who.householdId,
                    recipe.id,
                    String(body(req).key ?? ""),
                );
                return run === "addMentionedIngredient"
                    ? { status: 201, json: {} }
                    : { status: 204 };
            }),
        );
    }

    // ---- ingredients and unreadable lines
    fake.fallback(
        "POST",
        `${R}/recipes/{id}/ingredients`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const denied = await gate(who, "recipe.edit");
            if (denied) return denied;
            const recipe = await recipeOr404(who, p.id!);
            if (recipe instanceof Response) return recipe;
            const b = body(req);
            const food = lineFood(b);
            const domain = await import("../domain/recipes.js");
            if (!food) throw new domain.RecipeInputError("Enter a food name.");
            const { liveRecipesStore } = await import("../db/recipes.js");
            const { liveFoodsStore } = await import("../db/foods.js");
            const input = {
                householdId: who.householdId,
                recipeId: recipe.id,
                amount: (b.amount as number | null | undefined) ?? null,
                unit: (b.unit as string | undefined) || undefined,
            };
            const added =
                "foodId" in food
                    ? await domain.addRecipeIngredientById(
                          liveRecipesStore(),
                          liveFoodsStore(),
                          { ...input, foodId: food.foodId },
                      )
                    : await domain.addRecipeManualIngredient(
                          liveRecipesStore(),
                          liveFoodsStore(),
                          {
                              ...input,
                              name: food.name,
                              onSimilar: food.onSimilar,
                          },
                      );
            await rememberAlias(
                who.householdId,
                b.remember_alias,
                added.foodId,
            );
            return { status: 201, json: ingredientOut(added) };
        }),
    );
    fake.fallback(
        "PATCH",
        `${R}/recipes/{id}/ingredients/{ingredient_id}`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const denied = await gate(who, "recipe.edit");
            if (denied) return denied;
            const recipe = await recipeOr404(who, p.id!);
            if (recipe instanceof Response) return recipe;
            const b = body(req);
            const domain = await import("../domain/recipes.js");
            const { liveRecipesStore } = await import("../db/recipes.js");
            const { liveFoodsStore } = await import("../db/foods.js");
            const food =
                typeof b.food_id === "string" && b.food_id !== ""
                    ? { foodId: b.food_id }
                    : typeof b.food_name === "string" && b.food_name.trim()
                      ? {
                            name: b.food_name.trim(),
                            onSimilar: (b.new_food === true
                                ? "create"
                                : "ask") as "create" | "ask",
                        }
                      : undefined;
            const edited = await domain.editRecipeIngredient(
                liveRecipesStore(),
                liveFoodsStore(),
                {
                    householdId: who.householdId,
                    recipeId: recipe.id,
                    ingredientId: p.ingredient_id!,
                    amount: (b.amount as number | null | undefined) ?? null,
                    unit: String(b.unit ?? ""),
                    note: (b.note as string | null | undefined) ?? null,
                    food,
                },
            );
            await rememberAlias(
                who.householdId,
                b.remember_alias,
                edited.foodId,
            );
            return { json: ingredientOut(edited) };
        }),
    );
    fake.fallback(
        "DELETE",
        `${R}/recipes/{id}/ingredients/{ingredient_id}`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const denied = await gate(who, "recipe.edit");
            if (denied) return denied;
            const recipe = await recipeOr404(who, p.id!);
            if (recipe instanceof Response) return recipe;
            const domain = await import("../domain/recipes.js");
            const { liveRecipesStore } = await import("../db/recipes.js");
            try {
                await domain.removeRecipeIngredient(
                    liveRecipesStore(),
                    who.householdId,
                    recipe.id,
                    p.ingredient_id!,
                );
            } catch (err) {
                if (
                    err instanceof domain.RecipeInputError &&
                    err.message === "Unknown ingredient."
                ) {
                    return problem(404, "not_found", "Unknown ingredient.");
                }
                throw err;
            }
            return { status: 204 };
        }),
    );
    fake.fallback(
        "POST",
        `${R}/recipes/{id}/unresolved-lines/resolve`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const denied = await gate(who, "recipe.edit");
            if (denied) return denied;
            const recipe = await recipeOr404(who, p.id!);
            if (recipe instanceof Response) return recipe;
            const b = body(req);
            const food = lineFood(b);
            const domain = await import("../domain/recipes.js");
            if (!food) throw new domain.RecipeInputError("Enter a food name.");
            const { liveRecipesStore } = await import("../db/recipes.js");
            const { liveFoodsStore } = await import("../db/foods.js");
            const added = await domain.resolveLineAsIngredient(
                liveRecipesStore(),
                liveFoodsStore(),
                {
                    householdId: who.householdId,
                    recipeId: recipe.id,
                    line: String(b.line ?? "").trim(),
                    food,
                    amount: (b.amount as number | null | undefined) ?? null,
                    unit: (b.unit as string | undefined) || undefined,
                },
            );
            await rememberAlias(
                who.householdId,
                b.remember_alias,
                added.foodId,
            );
            return { status: 201, json: ingredientOut(added) };
        }),
    );
    fake.fallback(
        "POST",
        `${R}/recipes/{id}/unresolved-lines/drop`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const denied = await gate(who, "recipe.edit");
            if (denied) return denied;
            const recipe = await recipeOr404(who, p.id!);
            if (recipe instanceof Response) return recipe;
            const domain = await import("../domain/recipes.js");
            const { liveRecipesStore } = await import("../db/recipes.js");
            await domain.resolveUnresolvedLines(
                liveRecipesStore(),
                who.householdId,
                recipe.id,
                [String(body(req).line ?? "")],
            );
            return { status: 204 };
        }),
    );

    // ---- each person's version
    fake.fallback(
        "POST",
        `${R}/recipes/{id}/variants/me/changes`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const recipe = await recipeOr404(who, p.id!);
            if (recipe instanceof Response) return recipe;
            const b = body(req);
            const { setRecipeVariant } =
                await import("../domain/recipe-variants.js");
            const { liveRecipesStore, liveRecipeVariantsStore } =
                await import("../db/recipes.js");
            const { liveFoodsStore } = await import("../db/foods.js");
            await setRecipeVariant(
                liveRecipesStore(),
                liveFoodsStore(),
                liveRecipeVariantsStore(),
                {
                    householdId: who.householdId,
                    recipeId: recipe.id,
                    userId: who.userId,
                    action: b.action as never,
                    ingredientId:
                        (b.ingredient_id as string | undefined) ?? null,
                    amount:
                        (b.amount as number | null | undefined) ?? undefined,
                    unit: (b.unit as string | undefined) || undefined,
                    foodId: (b.food_id as string | undefined) || undefined,
                },
            );
            return { status: 201, json: {} };
        }),
    );
    fake.fallback(
        "DELETE",
        `${R}/recipes/{id}/variants/me`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const recipe = await recipeOr404(who, p.id!);
            if (recipe instanceof Response) return recipe;
            const { clearRecipeVariant } =
                await import("../domain/recipe-variants.js");
            const { liveRecipesStore, liveRecipeVariantsStore } =
                await import("../db/recipes.js");
            const cleared = await clearRecipeVariant(
                liveRecipesStore(),
                liveRecipeVariantsStore(),
                {
                    householdId: who.householdId,
                    recipeId: recipe.id,
                    userId: who.userId,
                    ingredientId: req.query.has("ingredient_id")
                        ? (req.query.get("ingredient_id") ?? "")
                        : null,
                },
            );
            return { json: { cleared: Number(cleared ?? 0) } };
        }),
    );

    // ---- comparing versions (owner and admins)
    const differenceOut = (d: Record<string, unknown>) => ({
        kind: d.kind,
        ref: d.ref,
        row_key: d.rowKey,
        ingredient_id: d.ingredientId ?? null,
        display_name: d.displayName,
        base: d.base ?? null,
        version: d.version ?? null,
        food_id: d.foodId ?? null,
        food_name: d.foodName ?? null,
    });
    fake.fallback(
        "GET",
        `${R}/recipes/{id}/versions`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const denied = await gate(who, "household.align_recipe_versions");
            if (denied) return denied;
            const recipe = await recipeOr404(who, p.id!);
            if (recipe instanceof Response) return recipe;
            const { compareVersions } =
                await import("../domain/recipe-variants.js");
            const { liveRecipesStore, liveRecipeVariantsStore } =
                await import("../db/recipes.js");
            const { listHouseholdMembers } = await import("../db/household.js");
            const ingredients = await liveRecipesStore().listIngredients(
                who.householdId,
                recipe.id,
            );
            const members = await listHouseholdMembers(who.householdId);
            const names = new Map(
                members.map((m) => [m.userId, m.displayName]),
            );
            const compare = compareVersions(
                { id: recipe.id, ingredients },
                await liveRecipeVariantsStore().listOverrides(
                    who.householdId,
                    recipe.id,
                ),
                members.map((m) => m.userId),
            );
            return {
                json: {
                    recipe_id: compare.recipeId,
                    base: ingredients.map(ingredientOut),
                    versions: compare.versions.map((v) => ({
                        user_id: v.userId,
                        display_name: names.get(v.userId) ?? "",
                        override_count: v.overrideCount,
                        differences: v.differences.map((d) =>
                            differenceOut(d as Record<string, unknown>),
                        ),
                    })),
                    using_base: compare.usingBase.map((u) => ({
                        user_id: u,
                        display_name: names.get(u) ?? "",
                    })),
                },
            };
        }),
    );
    fake.fallback(
        "POST",
        `${R}/recipes/{id}/versions/align`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const denied = await gate(who, "household.align_recipe_versions");
            if (denied) return denied;
            const recipe = await recipeOr404(who, p.id!);
            if (recipe instanceof Response) return recipe;
            const b = body(req);
            const { alignChange } =
                await import("../domain/recipe-variants.js");
            const {
                liveRecipesStore,
                liveRecipeVariantsStore,
                recipeAlignTransaction,
            } = await import("../db/recipes.js");
            const { liveFoodsStore } = await import("../db/foods.js");
            await alignChange(
                {
                    recipes: liveRecipesStore(),
                    foods: liveFoodsStore(),
                    variants: liveRecipeVariantsStore(),
                    transaction: recipeAlignTransaction(recipe.id),
                },
                {
                    householdId: who.householdId,
                    recipeId: recipe.id,
                    userId: String(b.user_id ?? ""),
                    ref: String(b.ref ?? ""),
                    rowKey: String(b.row_key ?? ""),
                },
            );
            return { json: {} };
        }),
    );
    fake.fallback(
        "GET",
        `${R}/recipes/{id}/versions/{user_id}/reset`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const denied = await gate(who, "household.align_recipe_versions");
            if (denied) return denied;
            const recipe = await recipeOr404(who, p.id!);
            if (recipe instanceof Response) return recipe;
            const { previewReset } =
                await import("../domain/recipe-variants.js");
            const { liveRecipesStore, liveRecipeVariantsStore } =
                await import("../db/recipes.js");
            const preview = await previewReset(
                liveRecipesStore(),
                liveRecipeVariantsStore(),
                {
                    householdId: who.householdId,
                    recipeId: recipe.id,
                    userId: p.user_id!,
                },
            );
            return {
                json: {
                    user_id: preview.userId,
                    override_count: preview.overrideCount,
                    row_keys: preview.rowKeys,
                    differences: preview.differences.map((d) =>
                        differenceOut(d as Record<string, unknown>),
                    ),
                },
            };
        }),
    );
    fake.fallback(
        "POST",
        `${R}/recipes/{id}/versions/{user_id}/reset`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const denied = await gate(who, "household.align_recipe_versions");
            if (denied) return denied;
            const recipe = await recipeOr404(who, p.id!);
            if (recipe instanceof Response) return recipe;
            const { resetVariant } =
                await import("../domain/recipe-variants.js");
            const {
                liveRecipesStore,
                liveRecipeVariantsStore,
                recipeAlignTransaction,
            } = await import("../db/recipes.js");
            const reset = await resetVariant(
                liveRecipesStore(),
                liveRecipeVariantsStore(),
                {
                    householdId: who.householdId,
                    recipeId: recipe.id,
                    userId: p.user_id!,
                    rowKeys: (body(req).row_keys as string[] | undefined) ?? [],
                    transaction: recipeAlignTransaction(recipe.id),
                },
            );
            return { json: { reset: Number(reset ?? 0) } };
        }),
    );

    // ---- drafts: save, discard; delete a recipe
    fake.fallback(
        "POST",
        `${R}/recipes/{id}/save`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const denied = await gate(who, "recipe.edit");
            if (denied) return denied;
            const recipe = await recipeOr404(who, p.id!);
            if (recipe instanceof Response) return recipe;
            const { saveRecipeDraft } = await import("../domain/recipes.js");
            const { liveRecipesStore } = await import("../db/recipes.js");
            const result = (await saveRecipeDraft(
                liveRecipesStore(),
                who.householdId,
                recipe.id,
            )) as { saved: boolean; alreadySaved?: boolean };
            return {
                json: {
                    saved: result.saved,
                    already_saved: result.alreadySaved === true,
                    problems: [],
                    recipe: {},
                },
            };
        }),
    );
    fake.fallback(
        "DELETE",
        `${R}/recipes/{id}/draft`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const denied = await gate(who, "recipe.edit");
            if (denied) return denied;
            const recipe = await recipeOr404(who, p.id!);
            if (recipe instanceof Response) return recipe;
            const domain = await import("../domain/recipes.js");
            const { can } = await import("../domain/permissions.js");
            const { liveRecipesStore } = await import("../db/recipes.js");
            const saved = (name: string) =>
                problem(
                    409,
                    "conflict",
                    `${name} was already saved, so it was not discarded.`,
                );
            if (!domain.isRecipeDraft(recipe)) return saved(recipe.name);
            domain.assertCanDeleteRecipe(recipe, {
                userId: who.userId,
                isOwner: can(who, "recipe.delete_any").ok,
            });
            const store = liveRecipesStore();
            if (!(await store.deleteDraftRecipe(who.householdId, recipe.id))) {
                const now = await store.getRecipe(who.householdId, recipe.id);
                return now ? saved(now.name) : problem(404, "not_found");
            }
            return { status: 204 };
        }),
    );
    fake.fallback(
        "DELETE",
        `${R}/recipes/{id}`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const denied = await gate(who, "recipe.edit");
            if (denied) return denied;
            const { deleteRecipe } = await import("../domain/recipes.js");
            const { can } = await import("../domain/permissions.js");
            const { liveRecipesStore } = await import("../db/recipes.js");
            const { liveNotifier } = await import("../db/notify.js");
            if (!/^[0-9a-f-]{36}$/i.test(p.id!))
                return problem(404, "not_found");
            const deleted = await deleteRecipe(
                liveRecipesStore(),
                who.householdId,
                p.id!,
                {
                    userId: who.userId,
                    isOwner: can(who, "recipe.delete_any").ok,
                },
                { notify: liveNotifier(who.householdId, who.userId) },
            );
            return deleted ? { status: 204 } : problem(404, "not_found");
        }),
    );

    // ---- cooking
    fake.fallback(
        "POST",
        `${R}/recipes/{id}/cook`,
        wrap(async (req, p) => cook(req, p.id!)),
    );

    // ---- the week plan
    fake.fallback(
        "POST",
        `${R}/plans`,
        wrap(async (req) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const denied = await gate(who, "recipe.edit");
            if (denied) return denied;
            const b = body(req);
            const recipe = await recipeOr404(who, String(b.recipe_id ?? ""));
            if (recipe instanceof Response) return recipe;
            const plan = await import("../domain/plan.js");
            const { getHouseholdMembership } =
                await import("../db/household.js");
            const memberIds = (
                (b.member_ids as string[] | undefined) ?? []
            ).map((id) => id.toLowerCase());
            for (const id of memberIds) {
                if (!(await getHouseholdMembership(id, who.householdId))) {
                    throw new plan.PlanInputError(
                        "Pick people who are in the household.",
                    );
                }
            }
            const { liveRecipesStore, liveRecipeVariantsStore: _v } =
                await import("../db/recipes.js");
            void _v;
            const memberPortions: Record<string, number> = {};
            for (const id of memberIds) {
                const saved = await liveRecipesStore().getPortion(
                    who.householdId,
                    recipe.id,
                    id,
                );
                if (saved) memberPortions[id] = saved.portionCount;
            }
            const { liveRecipePlansStore, planTransaction } =
                await import("../db/plans.js");
            const { householdToday } = await import("../db/restock.js");
            const { liveNotifier } = await import("../db/notify.js");
            const { isRecipeDraft } = await import("../domain/recipes.js");
            const servings = b.servings as number | undefined | null;
            const outcome = await plan.planRecipe(
                liveRecipePlansStore(),
                {
                    householdId: who.householdId,
                    recipeId: recipe.id,
                    recipeName: recipe.name,
                    recipeIsDraft: isRecipeDraft(recipe),
                    recipeYield: recipe.yieldPortions,
                    date: String(b.date ?? ""),
                    slot: String(b.slot ?? ""),
                    servings: servings ?? undefined,
                    repeat: (b.repeat as string | undefined) ?? "once",
                    days: (b.days as number[] | undefined) ?? [],
                    memberIds,
                    memberPortions,
                    today: await householdToday(who.householdId),
                    createdBy: who.userId,
                },
                {
                    transaction: planTransaction(
                        "plan-recipe",
                        who.householdId,
                    ),
                    notify: liveNotifier(who.householdId, who.userId),
                },
            );
            if (!outcome) return problem(404, "not_found");
            const asked =
                memberIds.length > 0
                    ? plan.defaultPlanServings(
                          recipe.yieldPortions,
                          memberIds,
                          memberPortions,
                      )
                    : (servings ?? recipe.yieldPortions);
            return {
                status: 201,
                json: {
                    plan: await planOut(outcome.plan),
                    already_planned: outcome.alreadyPlanned,
                    planned_servings: outcome.plan.servings,
                    asked_servings: asked,
                },
            };
        }),
    );
    fake.fallback(
        "PATCH",
        `${R}/plans/{plan_id}`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const denied = await gate(who, "recipe.edit");
            if (denied) return denied;
            const plan = await import("../domain/plan.js");
            const { liveRecipePlansStore, planTransaction } =
                await import("../db/plans.js");
            const { liveRecipesStore } = await import("../db/recipes.js");
            const { householdToday } = await import("../db/restock.js");
            const { liveNotifier } = await import("../db/notify.js");
            const planId = p.plan_id!;
            const store = liveRecipePlansStore();
            if (
                !/^[0-9a-f-]{36}$/i.test(planId) &&
                plan.parseRuleEntryId(planId) === null
            ) {
                return problem(404, "not_found");
            }
            const existing = await store.getPlan(who.householdId, planId);
            if (!existing) return problem(404, "not_found");
            const b = body(req);
            const recipeInput = (b.recipe_id as string | undefined)?.trim();
            if (
                recipeInput !== undefined &&
                !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(
                    recipeInput,
                )
            ) {
                throw new plan.PlanInputError("Pick a recipe from the list.");
            }
            const servingsInput = b.servings as number | undefined;
            const named = (existing.memberIds?.length ?? 0) > 0;
            const servings =
                servingsInput === undefined ||
                (named && servingsInput === existing.servings)
                    ? undefined
                    : plan.checkPlanServingsCapped(servingsInput);
            const repeat = b.repeat as string | undefined;
            const updated = await plan.updatePlannedRecipe(
                store,
                who.householdId,
                planId,
                {
                    recipeId: recipeInput,
                    date: String(b.date ?? "").trim(),
                    slot: String(b.slot ?? ""),
                    servings,
                    repeat,
                    days:
                        repeat === "days"
                            ? ((b.days as number[] | undefined) ?? [])
                            : undefined,
                },
                {
                    recipes: liveRecipesStore(),
                    today: await householdToday(who.householdId),
                    notify: liveNotifier(who.householdId, who.userId),
                    transaction: planTransaction(
                        "plan-recipe",
                        who.householdId,
                    ),
                },
            );
            if (!updated) return problem(404, "not_found");
            return {
                json: {
                    plan: await planOut(updated.plan),
                    repeat: updated.repeat,
                    changed: !updated.unchanged,
                    already_planned: updated.alreadyPlanned,
                },
            };
        }),
    );
    fake.fallback(
        "DELETE",
        `${R}/plans/{plan_id}`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const denied = await gate(who, "recipe.edit");
            if (denied) return denied;
            const plan = await import("../domain/plan.js");
            const planId = p.plan_id!;
            if (
                !/^[0-9a-f-]{36}$/i.test(planId) &&
                plan.parseRuleEntryId(planId) === null
            ) {
                return problem(404, "not_found");
            }
            const { liveRecipePlansStore } = await import("../db/plans.js");
            const { liveRecipesStore } = await import("../db/recipes.js");
            const { liveNotifier } = await import("../db/notify.js");
            const removed = await plan.unplanRecipe(
                liveRecipePlansStore(),
                who.householdId,
                planId,
                {
                    recipes: liveRecipesStore(),
                    notify: liveNotifier(who.householdId, who.userId),
                },
                req.query.get("scope") === "series" ? "series" : "day",
            );
            return removed ? { status: 204 } : problem(404, "not_found");
        }),
    );
    fake.fallback(
        "POST",
        `${R}/plans/missing/grocery`,
        wrap(async (req) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const denied = await gate(who, "recipe.edit");
            if (denied) return denied;
            const { loadWeekPlanInputs } =
                await import("../web/loaders-plan.js");
            const week = await import("../domain/plan-week.js");
            const inputs = await loadWeekPlanInputs(who.householdId);
            const missing = week.missingForPlan(
                inputs.plans,
                inputs.recipes,
                inputs.stock,
                {
                    from: inputs.today,
                    days: week.WEEK_PLAN_DAYS,
                    foodsById: inputs.foodsById,
                },
            );
            const picked = body(req).food_ids as string[] | undefined | null;
            const lines = week.pickMissingLines(missing, picked ?? null);
            const empty = {
                missing: missing.length,
                added: [],
                on_list: [],
                unknown: [],
                skipped: [],
            };
            if (lines.length === 0) return { json: empty };
            const { liveGroceryStore } = await import("../db/grocery.js");
            const { liveSettingsStore } = await import("../db/settings.js");
            const { liveFoodsStore } = await import("../db/foods.js");
            const { planTransaction } = await import("../db/plans.js");
            const result = await week.addMissingToGroceries(
                liveGroceryStore(),
                liveSettingsStore(),
                liveFoodsStore(),
                { householdId: who.householdId, lines },
                {
                    transaction: planTransaction(
                        "plan-missing",
                        who.householdId,
                    ),
                },
            );
            return {
                json: {
                    missing: missing.length,
                    added: result.added.map((l) => ({
                        line_id: l.id,
                        food_id: l.foodId,
                        display_name: l.displayName,
                        amount: l.quantity?.amount ?? null,
                        unit: l.quantity?.unit ?? null,
                        store_id: l.storeId,
                        note: l.note ?? null,
                    })),
                    on_list: result.onList.map((e) => ({
                        food_id: e.line.foodId,
                        display_name: e.line.displayName,
                        existing_line_id: e.existing.id,
                    })),
                    unknown: result.unknown.map((e) => ({
                        food_id: e.line.foodId,
                        display_name: e.line.displayName,
                        notice: e.notice,
                    })),
                    skipped: result.skipped.map((e) => ({
                        food_id: e.line.foodId,
                        display_name: e.line.displayName,
                        reason: e.reason,
                    })),
                },
            };
        }),
    );

    // ---- imports
    fake.fallback(
        "POST",
        `${R}/imports/url`,
        wrap(async (req) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const b = body(req);
            const fetcher = await import("../recipe-url-fetcher.js");
            const url = String(b.url ?? "");
            const text = (b.text as string | undefined) ?? undefined;
            const pausedText =
                (b.paused_text as string | undefined) ?? text ?? "";
            if (
                url.trim() !== "" &&
                fetcher.linkImportPaused({
                    text: pausedText,
                    readerEnabled: await fetcher.recipeLinkReaderEnabled(
                        who.householdId,
                    ),
                })
            ) {
                return {
                    json: {
                        ...emptyOutcome("paste_needed"),
                        message: fetcher.RECIPE_LINK_READER_PAUSED_WEB_MESSAGE,
                    },
                };
            }
            const { importRecipeFromUrl } =
                await import("../domain/recipe-import.js");
            const outcome = await importRecipeFromUrl(
                await importDeps(who.householdId),
                {
                    householdId: who.householdId,
                    creatorId: who.userId,
                    url,
                    text,
                    credit:
                        (b.credit as string | undefined)?.trim() || undefined,
                    textOrigin:
                        b.text_origin === "shared" ? "shared" : "pasted",
                    retry: b.retry === true,
                },
            );
            return { json: await outcomeOut(outcome) };
        }),
    );
    fake.fallback(
        "POST",
        `${R}/imports/text`,
        wrap(async (req) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const b = body(req);
            const { importRecipeFromSharedText } =
                await import("../domain/recipe-import.js");
            const outcome = await importRecipeFromSharedText(
                await importDeps(who.householdId),
                {
                    householdId: who.householdId,
                    creatorId: who.userId,
                    text: String(b.text ?? ""),
                    credit:
                        (b.credit as string | undefined)?.trim() || undefined,
                    textOrigin:
                        b.text_origin === "shared" ? "shared" : "pasted",
                },
            );
            return { json: await outcomeOut(outcome) };
        }),
    );
    fake.fallback(
        "POST",
        `${R}/imports/shared`,
        wrap(async (req) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            if (!(await shareLinksOn(who))) return problem(404, "not_found");
            const b = body(req);
            const url = typeof b.url === "string" ? b.url.trim() : "";
            const document = typeof b.document === "string" ? b.document : "";
            if (url !== "" && document.trim() !== "") {
                return problem(
                    422,
                    "invalid_input",
                    "Give either a url or a document, not both.",
                );
            }
            const shared = await import("../sharing-import.js");
            try {
                const result = await shared.importSharedRecipeForHousehold({
                    householdId: who.householdId,
                    creatorId: who.userId,
                    input: url || document,
                });
                return {
                    status: 201,
                    json: {
                        recipe: { id: result.recipe.id },
                        matched: 0,
                        created: 0,
                        renamed_from: null,
                    },
                };
            } catch (err) {
                const failure = shared.sharedImportFailure(err);
                if (!failure) throw err;
                return problem(422, "invalid_input", failure.message, {
                    reason: failure.code,
                });
            }
        }),
    );

    // ---- share links (`mcp-share-links`)
    fake.fallback(
        "POST",
        `${R}/share-links`,
        wrap(async (req) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            if (!(await shareLinksOn(who))) return problem(404, "not_found");
            const b = body(req);
            const sharing = await import("../domain/sharing.js");
            const { liveShareLinkStore } = await import("../db/share-links.js");
            const { liveRecipesStore } = await import("../db/recipes.js");
            const { now } = await import("../domain/clock.js");
            try {
                const made = await sharing.createShareLink(
                    liveShareLinkStore(),
                    {
                        householdId: who.householdId,
                        kind: b.kind === "recipe" ? "recipe" : "grocery_list",
                        targetId:
                            b.kind === "recipe"
                                ? String(b.recipe_id ?? "")
                                : null,
                        createdBy: who.userId,
                        expiresInDays:
                            (b.expires_in_days as number | null | undefined) ??
                            undefined,
                    },
                    now(),
                    liveRecipesStore(),
                );
                return {
                    status: 201,
                    json: {
                        link: shareLinkOut(made.link),
                        url: sharing.shareLinkUrl(
                            "http://api.test",
                            made.token,
                        ),
                    },
                };
            } catch (err) {
                if (
                    err instanceof sharing.ShareLinkInputError &&
                    b.kind === "recipe"
                ) {
                    return problem(404, "not_found");
                }
                throw err;
            }
        }),
    );
    fake.fallback(
        "GET",
        `${R}/share-links`,
        wrap(async (req) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            if (!(await shareLinksOn(who))) return problem(404, "not_found");
            const { liveShareLinkStore } = await import("../db/share-links.js");
            const links = await liveShareLinkStore().listForHousehold(
                who.householdId,
            );
            return { json: { links: links.map(shareLinkOut) } };
        }),
    );
    fake.fallback(
        "DELETE",
        `${R}/share-links/{id}`,
        wrap(async (req, p) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            if (!(await shareLinksOn(who))) return problem(404, "not_found");
            const { revokeShareLink } = await import("../domain/sharing.js");
            const { liveShareLinkStore } = await import("../db/share-links.js");
            const { now } = await import("../domain/clock.js");
            const link = await revokeShareLink(
                liveShareLinkStore(),
                who.householdId,
                p.id!,
                now(),
            );
            return link ? { status: 204 } : problem(404, "not_found");
        }),
    );

    // ---- blocked links (Settings › Household › Readers)
    fake.fallback(
        "GET",
        `${R}/fetch-refusals`,
        wrap(async (req) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const { recipeFetchMemory } = await import("../db/fetch-memory.js");
            return {
                json: {
                    hosts: await refusalHosts(
                        recipeFetchMemory(),
                        who.householdId,
                    ),
                },
            };
        }),
    );
    fake.fallback(
        "DELETE",
        `${R}/fetch-refusals`,
        wrap(async (req) => {
            const who = await member(req);
            if (!who) return problem(403, "no_household");
            const denied = await gate(who, "household.manage");
            if (denied) return denied;
            const { recipeFetchMemory } = await import("../db/fetch-memory.js");
            const { normalizeMemoryHost } =
                await import("../domain/fetch-memory.js");
            const memory = recipeFetchMemory();
            const raw = req.query.get("host");
            if (raw === null) {
                const hosts = await refusalHosts(memory, who.householdId);
                for (const host of hosts) {
                    await memory.clearRefusal(who.householdId, host);
                }
                return { json: { cleared: hosts.length } };
            }
            const host = normalizeMemoryHost(raw.trim());
            if (!host) {
                return problem(422, "invalid_input", "Enter a valid host.");
            }
            await memory.clearRefusal(who.householdId, host);
            return { json: { cleared: 1 } };
        }),
    );
}

async function refusalHosts(
    memory: import("../domain/fetch-memory.js").FetchMemoryStore,
    householdId: string,
): Promise<string[]> {
    const { now } = await import("../domain/clock.js");
    const at = now();
    const hosts: string[] = [];
    let after: { refusedAt: string; host: string } | undefined;
    for (;;) {
        const page = await memory.listRefusals(householdId, {
            limit: 200,
            after,
            now: at,
        });
        if (page.length === 0) return hosts;
        for (const row of page) hosts.push(row.host);
        const last = page[page.length - 1]!;
        after = { refusedAt: last.refusedAt, host: last.host };
    }
}

async function importDeps(householdId: string) {
    const { getHouseholdConfig } = await import("../db/household.js");
    const { liveRecipesStore } = await import("../db/recipes.js");
    const { liveFoodsStore } = await import("../db/foods.js");
    const { recipeImportFetcher, recipeFetchMemory } =
        await import("../recipe-url-fetcher.js");
    const { liveSocialReaderStatusStore } =
        await import("../db/social-readers.js");
    const { run } = await import("../db/sql.js");
    const config = await getHouseholdConfig(householdId);
    return {
        recipes: liveRecipesStore(),
        foods: liveFoodsStore(),
        fetcher: await recipeImportFetcher({ householdId }),
        memory: recipeFetchMemory(),
        transaction: <T>(fn: () => Promise<T>) => run(async () => fn()),
        readers: config.preferences.socialReaders,
        readerStatus: liveSocialReaderStatusStore(),
    };
}

function emptyOutcome(status: string): Json {
    return {
        status,
        recipe_id: null,
        recipe_name: null,
        verification: null,
        problems: [],
        source: null,
        unresolved_lines: [],
        reader_failure: null,
        message: "",
        from_memory: false,
        remembered_until: null,
    };
}

async function outcomeOut(
    outcome: import("../domain/recipe-import.js").RecipeImportOutcome,
): Promise<Json> {
    const { importOutcomeMessage } = await import("../domain/recipe-import.js");
    return {
        status: outcome.status,
        recipe_id: outcome.recipeId,
        recipe_name: outcome.recipeName,
        verification: outcome.verification,
        problems: outcome.problems.map((p) => ({
            code: p.code,
            message: p.message,
            ingredient_id: p.ingredientId,
            line: p.line,
        })),
        source: outcome.source
            ? {
                  kind: outcome.source.kind,
                  url: outcome.source.url,
                  label: outcome.source.label,
              }
            : null,
        unresolved_lines: outcome.unresolvedLines,
        reader_failure: outcome.readerFailure,
        message: importOutcomeMessage(outcome),
        from_memory: outcome.fromMemory,
        remembered_until: outcome.rememberedUntil,
    };
}

/**
 * The cook sheet, as the web's route ran it on the TS stores: with a logged
 * serving the meal is written first and its key claims the submit; without
 * one the key names the ledger rows the cook writes.
 */
async function cook(req: FakeRequest, recipeId: string): Promise<Answer> {
    const who = await member(req);
    if (!who) return problem(403, "no_household");
    const denied = await gate(who, "recipe.edit");
    if (denied) return denied;
    const recipe = await recipeOr404(who, recipeId);
    if (recipe instanceof Response) return recipe;
    const b = body(req);
    const servings = Number(b.total_portions);
    const domain = await import("../domain/recipes.js");
    if (!Number.isFinite(servings) || servings <= 0) {
        throw new domain.RecipeInputError("Enter servings greater than zero.");
    }
    if (servings > 999) {
        throw new domain.RecipeInputError("Keep it to 999 servings or fewer.");
    }
    const { getHouseholdMembership } = await import("../db/household.js");
    const versionRaw = typeof b.version === "string" ? b.version : "";
    const version = versionRaw
        ? (await getHouseholdMembership(versionRaw, who.householdId))?.userId
        : undefined;
    const submitKey = typeof b.submit_key === "string" ? b.submit_key : "";
    const logServing = b.log_serving === true;
    const cookKey = !logServing && submitKey ? submitKey : null;
    const { liveRecipesStore, liveRecipeVariantsStore } =
        await import("../db/recipes.js");
    const { liveFridgeStore } = await import("../db/fridge.js");
    const { liveFoodsStore } = await import("../db/foods.js");
    const { inStockTransaction, liveStockStore } =
        await import("../db/stock.js");
    const { cookClaimId, cookRecipe } = await import("../domain/stock.js");
    const { deleteMeal, insertMeal } = await import("../db/nutrition.js");
    const { getProfile } = await import("../db/profiles.js");
    const { mealWriteFromItems } = await import("../meal-write.js");
    const { guessMealType, validateTz } = await import("../domain/tz.js");
    let insertedMealId: string | null = null;
    try {
        if (logServing) {
            const profile = await getProfile(who.userId);
            const slotRaw = String(b.meal_type ?? "")
                .trim()
                .toLowerCase();
            const slot = ["breakfast", "lunch", "dinner", "snack"].includes(
                slotRaw,
            )
                ? slotRaw
                : guessMealType(
                      profile?.timezone && validateTz(profile.timezone)
                          ? profile.timezone
                          : "UTC",
                  );
            const meal = await mealWriteFromItems(
                who.householdId,
                [{ recipeId, portions: 1 }],
                undefined,
                who.userId,
            );
            const inserted = await insertMeal(who.userId, {
                description: meal.description,
                meal_type: slot as never,
                ...meal.totals,
                items: meal.items,
                item_digest: meal.item_digest,
                idempotency_key: submitKey
                    ? `cook:${recipeId}:${submitKey}`
                    : undefined,
            });
            if (inserted.deduplicated) {
                return {
                    json: {
                        already_cooked: true,
                        total_portions: servings,
                        shortfalls: [],
                        unmeasured: [],
                    },
                };
            }
            insertedMealId = inserted.meal.id;
        }
        const cooked = await inStockTransaction(() =>
            cookRecipe(
                liveRecipesStore(),
                liveFridgeStore(),
                liveStockStore(),
                liveFoodsStore(),
                {
                    householdId: who.householdId,
                    recipeId,
                    totalPortions: servings,
                    deductStock: true,
                    actorUserId: who.userId,
                    submitKey: cookKey,
                    ...(version
                        ? {
                              memberPortions: [
                                  { userId: version, portions: servings },
                              ],
                              variants: liveRecipeVariantsStore(),
                          }
                        : {}),
                },
            ),
        );
        return {
            json: {
                already_cooked: cooked.alreadyCooked === true,
                total_portions: servings,
                shortfalls: cooked.shortfalls.map((s) => ({
                    food_id: s.foodId ?? null,
                    display_name: s.displayName,
                    amount: (s as { amount?: number }).amount ?? 0,
                    unit: (s as { unit?: string }).unit ?? "",
                    unknown_factor:
                        (s as { unknownFactor?: boolean }).unknownFactor ===
                        true,
                })),
                unmeasured: cooked.unmeasured.map((u) => ({
                    food_id: u.foodId ?? null,
                    display_name: u.displayName,
                })),
            },
        };
    } catch (err) {
        // A request for the same sheet that got in first has cooked by now.
        if (
            cookKey &&
            (await liveStockStore()
                .hasMovement(
                    who.householdId,
                    cookClaimId(who.householdId, recipeId, cookKey),
                )
                .catch(() => false))
        ) {
            return {
                json: {
                    already_cooked: true,
                    total_portions: servings,
                    shortfalls: [],
                    unmeasured: [],
                },
            };
        }
        if (insertedMealId) {
            await deleteMeal(who.userId, insertedMealId).catch(() => {});
        }
        throw err;
    }
}
