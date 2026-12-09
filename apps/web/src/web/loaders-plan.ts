/**
 * What This week on Today and Recipes is read from: the week view's rows (the
 * plans, the recipes, the fridge and the catalog the api sent) made into the
 * page's week. Kept apart from `loaders-recipes.ts` so the pages that only
 * show the week can be tested with this one module.
 */
import type { ApiSchemas } from "@foodable/contract";
import type { FridgeSnapshot } from "../view/lib/fridge.js";
import type { Catalog } from "../view/kitchen.js";
import { weekPlanRowsOf, type RecipeSet } from "../view/recipes.js";
import {
    buildWeekPlanView,
    type WeekPlanView,
} from "./pages/v2/recipes-plan.js";

/**
 * This week from a view's rows: seven days, the plans on them, what is
 * missing, and what a planned entry's edit sheet needs (the saved recipes for
 * its Recipe menu, how each repeat repeats for its Repeat row).
 */
export async function weekPlanViewOf(input: {
    week: ApiSchemas["PlanRows"];
    recipes: RecipeSet;
    fridge: FridgeSnapshot;
    catalog: Catalog;
}): Promise<WeekPlanView> {
    return buildWeekPlanView(await weekPlanRowsOf(input));
}
