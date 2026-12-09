// A person's own version of a recipe. The recipe keeps one base; each member
// may override single ingredients of it, and their version is the base with
// those rows applied. Nothing here copies the base: a base edit reaches every
// version except at an ingredient that version overrides.
//
// Pure functions plus a store seam (types, an in-memory twin of the Postgres
// adapter in `db/recipes.ts`, row mappers). Cook, the grocery list, the week
// plan and logged meals call `recipeNeeds` and `variantFor` instead of reading
// the base ingredients directly.

import { familyIdOf, type FoodQuantityFactors } from "./food-quantity.js";
import { amountInUnit } from "./linking.js";
import { canonicalFactor, dimensionOf, isQuantityUnit } from "./quantity.js";
import {
    RecipeInputError,
    type RecipeIngredient,
    type RecipeReads,
} from "./recipes.js";

export const VARIANT_ACTIONS = ["remove", "amount", "food", "add"] as const;
export type VariantAction = (typeof VARIANT_ACTIONS)[number];

/**
 * One change a person makes to the base recipe. `userId` is the member it
 * belongs to, keyed like `recipe_portions.user_id`.
 *
 * - `remove`: the base ingredient is left out.
 * - `amount`: `amount` and `unit` replace the base's; a null amount is "to
 *   taste".
 * - `food`: `foodId` and `displayName` replace the base's food; an `amount`
 *   (with its `unit`) replaces the base amount too. No amount and no unit
 *   keeps the base's; no amount with a unit is the person's "to taste".
 * - `add`: an ingredient only this person has (`ingredientId` null).
 */
export type RecipeVariantOverride = {
    id: string;
    householdId: string;
    recipeId: string;
    userId: string;
    ingredientId: string | null;
    action: VariantAction;
    amount: number | null;
    unit: string | null;
    foodId: string | null;
    displayName: string | null;
    createdAt: string;
    updatedAt: string;
};

/** Every method is scoped to one household: an id from another names nothing. */
/** The version reads the pure functions here make: the web answers them from the api's rows (`view/recipes.ts`), never from a database. */
export type VariantReads = {
    /** Every override of the recipe, every member's, oldest first. */
    listOverrides(
        householdId: string,
        recipeId: string,
    ): Promise<RecipeVariantOverride[]>;
    /** The overrides of several recipes at once, every member's, oldest first. */
    listOverridesForRecipes(
        householdId: string,
        recipeIds: readonly string[],
    ): Promise<RecipeVariantOverride[]>;
};
/** What one ingredient of a version is, against the base. */
export type VariantChange = "amount" | "food" | "add";

export type VariantIngredient = RecipeIngredient & {
    /** The base ingredient this line comes from; null on an added one. */
    baseIngredientId: string | null;
    /** How the line differs from the base; null when it is the base's own. */
    change: VariantChange | null;
};

/** A member's version of a recipe: the base with their overrides applied. */
export type RecipeVariant = {
    userId: string;
    /** In the base's order, then the added ingredients, oldest first. */
    ingredients: VariantIngredient[];
    /** Base ingredients this version leaves out. */
    removed: RecipeIngredient[];
    /** How many overrides took effect; 0 means the version is the base. */
    overrideCount: number;
};

/**
 * Member ids are uuids, stored lower case; a person typing one may not. They
 * name the same member whatever the case.
 */
export function sameMember(a: string, b: string): boolean {
    return a.toLowerCase() === b.toLowerCase();
}

function baseLine(ingredient: RecipeIngredient): VariantIngredient {
    return {
        ...ingredient,
        quantity: ingredient.quantity ? { ...ingredient.quantity } : null,
        baseIngredientId: ingredient.id,
        change: null,
    };
}

/**
 * `userId`'s version of the recipe. Only that person's overrides apply, and
 * only those still pointing at a base ingredient the recipe has: when a base
 * ingredient is deleted its overrides go with it (a cascade in the database),
 * and one left behind in memory is ignored here, so a removed ingredient never
 * resurfaces in a version.
 *
 * A base edit flows through: the version reads the base ingredient as it is
 * now, and an override replaces only what it names (an `amount` row the
 * amount and unit, a `food` row the food).
 */
export function variantFor(
    recipe: { id: string; ingredients: readonly RecipeIngredient[] },
    overrides: readonly RecipeVariantOverride[],
    userId: string,
): RecipeVariant {
    const mine = overrides.filter(
        (row) => row.recipeId === recipe.id && sameMember(row.userId, userId),
    );
    const byIngredient = new Map<string, RecipeVariantOverride>();
    const added: RecipeVariantOverride[] = [];
    for (const row of mine) {
        if (row.action === "add" || row.ingredientId == null) {
            if (row.action === "add") added.push(row);
            continue;
        }
        byIngredient.set(row.ingredientId, row);
    }
    const ingredients: VariantIngredient[] = [];
    const removed: RecipeIngredient[] = [];
    let applied = 0;
    for (const base of recipe.ingredients) {
        const row = byIngredient.get(base.id);
        if (!row) {
            ingredients.push(baseLine(base));
            continue;
        }
        applied++;
        if (row.action === "remove") {
            removed.push(base);
            continue;
        }
        if (row.action === "amount") {
            ingredients.push({
                ...baseLine(base),
                quantity:
                    row.amount == null
                        ? null
                        : {
                              amount: row.amount,
                              unit: row.unit ?? base.quantity?.unit ?? "g",
                          },
                change: "amount",
            });
            continue;
        }
        // food
        ingredients.push({
            ...baseLine(base),
            foodId: row.foodId ?? base.foodId,
            displayName: row.displayName ?? base.displayName,
            quantity:
                row.amount == null
                    ? row.unit != null
                        ? null
                        : base.quantity
                          ? { ...base.quantity }
                          : null
                    : {
                          amount: row.amount,
                          unit: row.unit ?? base.quantity?.unit ?? "g",
                      },
            change: "food",
        });
    }
    const sorted = [...added].sort(
        (a, b) =>
            a.createdAt.localeCompare(b.createdAt) || a.id.localeCompare(b.id),
    );
    let sortOrder = recipe.ingredients.reduce(
        (max, row) => Math.max(max, row.sortOrder),
        -1,
    );
    for (const row of sorted) {
        applied++;
        sortOrder += 1;
        ingredients.push({
            id: row.id,
            householdId: row.householdId,
            recipeId: row.recipeId,
            kind: "food",
            displayName: row.displayName ?? "",
            quantity:
                row.amount == null
                    ? null
                    : { amount: row.amount, unit: row.unit ?? "g" },
            foodId: row.foodId,
            sortOrder,
            note: null,
            baseIngredientId: null,
            change: "add",
        });
    }
    return { userId, ingredients, removed, overrideCount: applied };
}
/** A member and how many portions of a recipe they eat. */
export type MemberPortion = { userId: string; portions: number };

/**
 * One line of what a cook or a shop needs in all: the amount is the total
 * across every person's version, not per portion.
 */
export type RecipeNeedLine = {
    displayName: string;
    foodId: string | null;
    quantity: { amount: number; unit: string } | null;
};

/**
 * `q` in unit `to`, or null when the two cannot meet. Units of one kind (g and
 * kg) convert exactly, with no rounding to a tenth; units of different kinds
 * (g and ml, each) go through the foods' own factors.
 */
function convertNeed(
    q: { amount: number; unit: string },
    to: string,
    fromFood: FoodQuantityFactors | undefined,
    toFood: FoodQuantityFactors | undefined,
): number | null {
    if (q.unit === to) return q.amount;
    if (
        isQuantityUnit(q.unit) &&
        isQuantityUnit(to) &&
        q.unit !== "each" &&
        to !== "each" &&
        dimensionOf(q.unit) === dimensionOf(to)
    ) {
        return (q.amount * canonicalFactor(q.unit)) / canonicalFactor(to);
    }
    return amountInUnit(q, to, fromFood, toFood);
}

/**
 * What cooking or buying `totalPortions` of a recipe needs when some of the
 * portions are specific people's. Each member's portions use that member's
 * version of the recipe, and the portions nobody is named for (`totalPortions`
 * beyond the members' sum) use the base. The total is never below the
 * members' sum, so a member's portions are never cut.
 *
 * Lines are in the base's order (a swapped food stays at its place), added
 * ingredients after. An ingredient two people want in the same unit is one
 * line; in different units, one line each; the same food added by two
 * people in the same unit is one line. An unmeasured ingredient ("to taste")
 * is one line with no quantity, unless some version measures it.
 */
export function recipeNeeds(input: {
    ingredients: readonly RecipeIngredient[];
    yieldPortions: number;
    overrides: readonly RecipeVariantOverride[];
    members: readonly MemberPortion[];
    totalPortions: number;
    recipeId?: string;
    /**
     * The household's foods, when known: lets two lines of one food in units
     * of different kinds (grams and millilitres) meet through the food's own
     * density. Without it only units of one kind (g and kg) merge.
     */
    foodsById?: ReadonlyMap<string, FoodQuantityFactors>;
}): RecipeNeedLine[] {
    const recipeId = input.recipeId ?? input.ingredients[0]?.recipeId ?? "";
    const memberSum = input.members.reduce((sum, m) => sum + m.portions, 0);
    const basePortions = Math.max(0, input.totalPortions - memberSum);
    const shares: { userId: string | null; portions: number }[] = [];
    if (basePortions > 0) shares.push({ userId: null, portions: basePortions });
    for (const member of input.members) {
        shares.push({ userId: member.userId, portions: member.portions });
    }

    type Line = {
        group: string;
        rank: number;
        displayName: string;
        foodId: string | null;
        unit: string | null;
        amount: number;
        measured: boolean;
    };
    const lines = new Map<string, Line>();
    const order: string[] = [];
    const baseRank = new Map(
        input.ingredients.map((row, index) => [row.id, index]),
    );
    const addRank = input.ingredients.length;
    for (const share of shares) {
        const lineups: VariantIngredient[] =
            share.userId == null
                ? input.ingredients.map(baseLine)
                : variantFor(
                      { id: recipeId, ingredients: input.ingredients },
                      input.overrides,
                      share.userId,
                  ).ingredients;
        for (const line of lineups) {
            const rank =
                line.baseIngredientId == null
                    ? addRank
                    : (baseRank.get(line.baseIngredientId) ?? addRank);
            const unit = line.quantity?.unit ?? null;
            // What the line is (an ingredient of this food), whatever its unit.
            const group =
                line.baseIngredientId == null
                    ? `add:${line.foodId ?? line.displayName}`
                    : `${line.baseIngredientId}\0${line.foodId}`;
            const key = `${group}\0${unit}`;
            let into = lines.get(key);
            if (!into) {
                into = {
                    group,
                    rank,
                    displayName: line.displayName,
                    foodId: line.foodId,
                    unit,
                    amount: 0,
                    measured: line.quantity != null,
                };
                lines.set(key, into);
                order.push(key);
            }
            if (line.quantity != null) {
                into.amount +=
                    line.quantity.amount *
                    (share.portions / input.yieldPortions);
            }
        }
    }
    // An ingredient one person leaves "to taste" and another measures is one
    // measured line: the unmeasured twin of a same-ingredient, same-food line
    // that has an amount adds nothing.
    const measuredGroups = new Set(
        [...lines.values()]
            .filter((line) => line.measured)
            .map((line) => line.group),
    );
    const kept = order
        .map((key, index) => ({ line: lines.get(key)!, index }))
        .filter(({ line }) => line.measured || !measuredGroups.has(line.group))
        .sort((a, b) => a.line.rank - b.line.rank || a.index - b.index)
        .map(({ line }) => line);
    // One food in units that convert is one need, whichever version wrote
    // which unit: 300 g and 0.3 kg of flour are 600 g, netted against the
    // stock once. A unit that cannot be converted (cups of flour with no known
    // density) stays its own line.
    const foodsById = input.foodsById ?? new Map<string, FoodQuantityFactors>();
    const merged: Line[] = [];
    for (const line of kept) {
        if (line.measured && line.unit != null && line.foodId != null) {
            const family = familyIdOf(line.foodId, foodsById);
            const into = merged.find(
                (other) =>
                    other.measured &&
                    other.unit != null &&
                    other.foodId != null &&
                    familyIdOf(other.foodId, foodsById) === family &&
                    convertNeed(
                        { amount: 1, unit: line.unit! },
                        other.unit,
                        foodsById.get(line.foodId!),
                        foodsById.get(other.foodId),
                    ) != null,
            );
            if (into) {
                into.amount += convertNeed(
                    { amount: line.amount, unit: line.unit },
                    into.unit!,
                    foodsById.get(line.foodId),
                    foodsById.get(into.foodId!),
                )!;
                continue;
            }
        }
        merged.push({ ...line });
    }
    return merged.map((line) => ({
        displayName: line.displayName,
        foodId: line.foodId,
        quantity:
            line.measured && line.unit != null
                ? { amount: line.amount, unit: line.unit }
                : null,
    }));
}
/** One quantity as a recipe line holds it; null is "to taste". */
type LineQuantity = { amount: number; unit: string } | null;

/**
 * How one person's version differs from the base at one place. `ref` is what
 * `alignChange` takes to name the change: the base ingredient's id, or, for an
 * added line, the id of the person's own row. `rowKey` names that row as it
 * was read, so an align can tell it was saved again since.
 */
export type VersionDifference =
    | {
          kind: "removed";
          ref: string;
          /** Names the stored row as shown (`overrideKey`); align posts it back. */
          rowKey: string;
          ingredientId: string;
          displayName: string;
          base: LineQuantity;
      }
    | {
          kind: "amount";
          ref: string;
          /** Names the stored row as shown (`overrideKey`); align posts it back. */
          rowKey: string;
          ingredientId: string;
          displayName: string;
          base: LineQuantity;
          version: LineQuantity;
      }
    | {
          kind: "swapped";
          ref: string;
          /** Names the stored row as shown (`overrideKey`); align posts it back. */
          rowKey: string;
          ingredientId: string;
          /** The base's own name for the line. */
          displayName: string;
          foodId: string | null;
          /** The name of the food the person uses instead. */
          foodName: string;
          base: LineQuantity;
          version: LineQuantity;
      }
    | {
          kind: "added";
          ref: string;
          /** Names the stored row as shown (`overrideKey`); align posts it back. */
          rowKey: string;
          ingredientId: null;
          displayName: string;
          foodId: string | null;
          version: LineQuantity;
      };

/** Every difference between one person's version and the base, base order first. */
export function versionDifferences(
    recipe: { id: string; ingredients: readonly RecipeIngredient[] },
    overrides: readonly RecipeVariantOverride[],
    userId: string,
): VersionDifference[] {
    return differencesOf(
        recipe,
        variantFor(recipe, overrides, userId),
        overrides,
    );
}

function differencesOf(
    recipe: { ingredients: readonly RecipeIngredient[] },
    version: RecipeVariant,
    overrides: readonly RecipeVariantOverride[],
): VersionDifference[] {
    const out: VersionDifference[] = [];
    // The stored row behind a change: the person's row on a base ingredient,
    // or, for an added line, the row whose id the line carries.
    const keyOf = (ref: string, added: boolean) => {
        const row = overrides.find(
            (r) =>
                sameMember(r.userId, version.userId) &&
                (added ? r.id === ref : r.ingredientId === ref),
        );
        return row ? overrideKey(row) : "";
    };
    const gone = new Set(version.removed.map((row) => row.id));
    for (const base of recipe.ingredients) {
        if (gone.has(base.id)) {
            out.push({
                kind: "removed",
                ref: base.id,
                rowKey: keyOf(base.id, false),
                ingredientId: base.id,
                displayName: base.displayName,
                base: base.quantity,
            });
            continue;
        }
        const line = version.ingredients.find(
            (row) => row.baseIngredientId === base.id && row.change,
        );
        if (line?.change === "amount") {
            out.push({
                kind: "amount",
                ref: base.id,
                rowKey: keyOf(base.id, false),
                ingredientId: base.id,
                displayName: base.displayName,
                base: base.quantity,
                version: line.quantity,
            });
        } else if (line?.change === "food") {
            out.push({
                kind: "swapped",
                ref: base.id,
                rowKey: keyOf(base.id, false),
                ingredientId: base.id,
                displayName: base.displayName,
                foodId: line.foodId,
                foodName: line.displayName,
                base: base.quantity,
                version: line.quantity,
            });
        }
    }
    for (const line of version.ingredients) {
        if (line.change !== "add") continue;
        out.push({
            kind: "added",
            ref: line.id,
            rowKey: keyOf(line.id, true),
            ingredientId: null,
            displayName: line.displayName,
            foodId: line.foodId,
            version: line.quantity,
        });
    }
    return out;
}

export type VersionsCompare = {
    recipeId: string;
    /** The base recipe's lines, in order. */
    base: {
        ingredientId: string;
        displayName: string;
        foodId: string | null;
        quantity: LineQuantity;
    }[];
    /** Members with a version, in the order given, and how theirs differs. */
    versions: {
        userId: string;
        overrideCount: number;
        differences: VersionDifference[];
    }[];
    /** Members who use the base as it is. */
    usingBase: string[];
};

/**
 * The admin's compare view: the base lines, each member's differences from
 * them, and who has no version. Only `memberIds` are looked at, so a row left
 * by someone who has since left the household shows nowhere.
 */
export function compareVersions(
    recipe: { id: string; ingredients: readonly RecipeIngredient[] },
    overrides: readonly RecipeVariantOverride[],
    memberIds: readonly string[],
): VersionsCompare {
    const versions: VersionsCompare["versions"] = [];
    const usingBase: string[] = [];
    for (const userId of memberIds) {
        const version = variantFor(recipe, overrides, userId);
        if (version.overrideCount === 0) {
            usingBase.push(userId);
            continue;
        }
        versions.push({
            userId,
            overrideCount: version.overrideCount,
            differences: differencesOf(recipe, version, overrides),
        });
    }
    return {
        recipeId: recipe.id,
        base: recipe.ingredients.map((row) => ({
            ingredientId: row.id,
            displayName: row.displayName,
            foodId: row.foodId,
            quantity: row.quantity ? { ...row.quantity } : null,
        })),
        versions,
        usingBase,
    };
}
async function ownRows(
    recipes: RecipeReads,
    variants: VariantReads,
    input: { householdId: string; recipeId: string; userId: string },
) {
    const recipe = await recipes.getRecipe(input.householdId, input.recipeId);
    if (!recipe) throw new RecipeInputError("Unknown recipe.");
    const all = await variants.listOverrides(input.householdId, recipe.id);
    const mine = all.filter((row) => sameMember(row.userId, input.userId));
    if (mine.length === 0) {
        throw new RecipeInputError(
            "That person has no version of this recipe.",
        );
    }
    return { recipe, all, mine };
}

/**
 * What names one stored row to a confirm: its id and when it was last saved,
 * so a row saved again since the preview no longer matches.
 */
export function overrideKey(row: { id: string; updatedAt: string }): string {
    return `${row.id}@${row.updatedAt}`;
}

/**
 * What a reset would take back, changing nothing: how many rows, which ones
 * (`rowKeys`, which the confirm hands back), and how the person's version
 * differs from the base. Refused when they have no version.
 */
export async function previewReset(
    recipes: RecipeReads,
    variants: VariantReads,
    input: { householdId: string; recipeId: string; userId: string },
): Promise<{
    userId: string;
    overrideCount: number;
    rowKeys: string[];
    differences: VersionDifference[];
}> {
    const { recipe, all, mine } = await ownRows(recipes, variants, input);
    const base = await recipes.listIngredients(input.householdId, recipe.id);
    return {
        userId: mine[0]!.userId,
        overrideCount: mine.length,
        rowKeys: mine.map(overrideKey),
        differences: versionDifferences(
            { id: recipe.id, ingredients: base },
            all,
            input.userId,
        ),
    };
}
