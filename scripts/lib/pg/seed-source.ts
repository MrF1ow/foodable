// One owner with a food, a meal with an item and an export archive: the rows
// the pg tests copy, snapshot and compare. Kept out of the test files so
// importing it never pulls another test file's tests into a run.
import { SQL } from "bun";

export async function seedSource(
    url: string,
): Promise<{ userId: string; mealId: string }> {
    const sql = new SQL(url, { prepare: false, max: 1 });
    const userId = crypto.randomUUID();
    const householdId = crypto.randomUUID();
    const foodId = crypto.randomUUID();
    const mealId = crypto.randomUUID();
    try {
        await sql`
            insert into public.users (id, email, password_hash, created_at)
            values (${userId}, ${"import-test@example.com"}, ${"$2a$10$abcdefghijklmnopqrstuuABCDEFGHIJKLMNOPQRSTUVWXYZ012"}, now())
        `;
        await sql`
            insert into public.households (id, name, created_at)
            values (${householdId}, ${"Import Test"}, now())
        `;
        await sql`
            insert into public.household_members (
                household_id,
                user_id,
                role,
                display_name
            )
            values (${householdId}, ${userId}, ${"owner"}, ${"Import"})
        `;
        await sql`
            insert into public.foods (
                id,
                household_id,
                name,
                normalized_name,
                kind
            )
            values (${foodId}, ${householdId}, ${"Seed Food"}, ${"seed food"}, ${"food"})
        `;
        await sql`
            insert into public.meals (
                id,
                user_id,
                logged_at,
                meal_type,
                description,
                calories
            )
            values (
                ${mealId},
                ${userId},
                now(),
                ${"lunch"},
                ${"Import test meal"},
                ${500}
            )
        `;
        await sql`
            insert into public.meal_items (
                id,
                meal_id,
                user_id,
                food_id,
                label,
                amount,
                unit
            )
            values (
                ${crypto.randomUUID()},
                ${mealId},
                ${userId},
                ${foodId},
                ${"Seed Food"},
                ${100},
                ${"g"}
            )
        `;
        await sql`
            insert into public.export_archives (user_id, archive, expires_at)
            values (${userId}, ${Buffer.from("zip")}, now() + interval '1 hour')
        `;
        return { userId, mealId };
    } finally {
        await sql.close();
    }
}
