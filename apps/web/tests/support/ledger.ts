// The stock ledger invariant, read straight from a test database: for every
// live food, what the fridge holds equals the sum of its stock movements
// (`ledgerMatchesStock`).
import type { SQL } from "bun";
import { foodFromRow } from "../../src/view/lib/foods.js";
import { fridgeItemFromRow } from "../../src/view/lib/fridge.js";
import {
    ledgerMatchesStock,
    type StockMovement,
} from "../../src/view/lib/stock.js";

function movementOf(row: Record<string, unknown>): StockMovement {
    const text = (v: unknown) => (v == null ? null : String(v));
    return {
        id: String(row.id),
        householdId: String(row.household_id),
        foodId: String(row.food_id),
        fridgeItemId: text(row.fridge_item_id),
        delta: Number(row.delta),
        unit: String(row.unit),
        reason: row.reason as StockMovement["reason"],
        groceryLineId: text(row.grocery_line_id),
        recipeId: text(row.recipe_id),
        mealId: text(row.meal_id),
        actorUserId: text(row.actor_user_id),
        createdAt: String(row.created_at),
    };
}

/** The ids of the household's live foods whose ledger does not match its stock. */
export async function ledgerMismatches(
    sql: SQL,
    householdId: string,
): Promise<string[]> {
    const foods = (await sql`
        select * from public.foods
        where household_id = ${householdId} and archived_at is null
    `) as Record<string, unknown>[];
    const items = (await sql`
        select * from public.fridge_items where household_id = ${householdId}
    `) as Record<string, unknown>[];
    const moves = (await sql`
        select * from public.stock_movements where household_id = ${householdId}
    `) as Record<string, unknown>[];
    const bad: string[] = [];
    for (const row of foods) {
        const food = foodFromRow(row as never);
        const ok = ledgerMatchesStock(
            items
                .map((r) => fridgeItemFromRow(r as never))
                .filter((i) => i.foodId === food.id),
            moves.map(movementOf).filter((m) => m.foodId === food.id),
            food,
        );
        if (!ok) bad.push(food.id);
    }
    return bad;
}
