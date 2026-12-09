// Plain-SQL seeds for the web's database tests (the rows a person or the api
// would have written), so a test sets up what it needs without the api.
import type { SQL } from "bun";

export type SeededHousehold = {
    userId: string;
    householdId: string;
};

export type SeedHouseholdOptions = {
    /**
     * The owner's own agent delete switch. On by default, so a test that runs a
     * destructive tool as the owner is not refused; pass `false` to see the
     * switch's default for a person who never turned it on.
     */
    agentsCanDelete?: boolean;
};

export async function seedHousehold(
    sql: SQL,
    opts: SeedHouseholdOptions = {},
): Promise<SeededHousehold> {
    const userId = crypto.randomUUID();
    const householdId = crypto.randomUUID();
    const email = `test-${userId}@foodable.test`;
    await sql`
        insert into public.users (id, email)
        values (${userId}, ${email})
    `;
    await sql`
        insert into public.households (id, name)
        values (${householdId}, ${"Test household"})
    `;
    await sql`
        insert into public.household_members (
            household_id,
            user_id,
            role,
            display_name,
            agents_can_delete
        )
        values (
            ${householdId},
            ${userId},
            ${"owner"},
            ${"Owner"},
            ${opts.agentsCanDelete ?? true}
        )
    `;
    return { userId, householdId };
}

/**
 * Another member of a seeded household. Their agent switch is off unless the
 * test turns it on, as for a member added in the app.
 */
export async function seedMember(
    sql: SQL,
    householdId: string,
    opts: {
        role?: "member" | "admin";
        displayName?: string;
        agentsCanDelete?: boolean;
    } = {},
): Promise<string> {
    const userId = crypto.randomUUID();
    await sql`
        insert into public.users (id, email)
        values (${userId}, ${`test-${userId}@foodable.test`})
    `;
    await sql`
        insert into public.household_members (
            household_id,
            user_id,
            role,
            display_name,
            agents_can_delete
        )
        values (
            ${householdId},
            ${userId},
            ${opts.role ?? "member"},
            ${opts.displayName ?? "Member"},
            ${opts.agentsCanDelete ?? false}
        )
    `;
    return userId;
}

/** A signed-up person with no household. */
export async function seedUser(sql: SQL): Promise<string> {
    const userId = crypto.randomUUID();
    await sql`
        insert into public.users (id, email)
        values (${userId}, ${`test-${userId}@foodable.test`})
    `;
    return userId;
}

export async function seedGroceryStore(
    sql: SQL,
    householdId: string,
    name = "Main store",
): Promise<string> {
    const id = crypto.randomUUID();
    await sql`
        insert into public.grocery_stores (id, household_id, name, sort_order)
        values (${id}, ${householdId}, ${name}, ${0})
    `;
    return id;
}

export async function seedGrocerySection(
    sql: SQL,
    householdId: string,
    storeId: string,
    name = "Produce",
): Promise<string> {
    const id = crypto.randomUUID();
    await sql`
        insert into public.grocery_sections (
            id,
            household_id,
            store_id,
            name,
            sort_order,
            hidden,
            is_other
        )
        values (${id}, ${householdId}, ${storeId}, ${name}, ${0}, ${false}, ${false})
    `;
    return id;
}

export async function seedFridgeLocation(
    sql: SQL,
    householdId: string,
    name = "Fridge",
): Promise<string> {
    const id = crypto.randomUUID();
    await sql`
        insert into public.fridge_locations (id, household_id, name, sort_order)
        values (${id}, ${householdId}, ${name}, ${0})
    `;
    return id;
}

export async function seedFood(
    sql: SQL,
    householdId: string,
    opts?: {
        name?: string;
        kind?: "food" | "supply";
        normalizedName?: string;
    },
): Promise<string> {
    const id = crypto.randomUUID();
    const name = opts?.name ?? "Eggs";
    const kind = opts?.kind ?? "food";
    const normalizedName = opts?.normalizedName ?? name.toLowerCase();
    await sql`
        insert into public.foods (
            id,
            household_id,
            kind,
            name,
            normalized_name,
            default_unit,
            allergens
        )
        values (
            ${id},
            ${householdId},
            ${kind},
            ${name},
            ${normalizedName},
            ${"g"},
            ${sql.array([], "text")}
        )
    `;
    return id;
}

export async function seedFridgeItem(
    sql: SQL,
    householdId: string,
    locationId: string,
    foodId: string,
    opts?: { displayName?: string; amount?: number; unit?: string },
): Promise<string> {
    const displayName = opts?.displayName ?? "Contract fridge item";
    const amount = opts?.amount ?? 100;
    const unit = opts?.unit ?? "g";
    const [row] = await sql`
        insert into public.fridge_items (
            household_id,
            location_id,
            kind,
            display_name,
            amount,
            unit,
            food_id
        )
        values (
            ${householdId},
            ${locationId},
            ${"food"},
            ${displayName},
            ${amount},
            ${unit},
            ${foodId}
        )
        returning id
    `;
    return String(row.id);
}

/** One row of `table` matching `where`, as JSON (numerics as numbers), or null. */
export async function rowOf(
    sql: SQL,
    table: string,
    where: Record<string, unknown>,
): Promise<Record<string, any> | null> {
    const keys = Object.keys(where);
    const clause = keys.map((k, i) => `t."${k}" = $${i + 1}`).join(" and ");
    const rows = (await sql.unsafe(
        `select row_to_json(t) as row from public."${table}" t where ${clause} limit 1`,
        keys.map((k) => where[k]),
    )) as { row: Record<string, any> }[];
    return rows[0]?.row ?? null;
}

/** Insert `key` + `fields` into `table`, or update `fields` where `key` matches. */
export async function upsertRow(
    sql: SQL,
    table: string,
    key: Record<string, unknown>,
    fields: Record<string, unknown>,
): Promise<void> {
    const all = { ...key, ...fields };
    const conflict = Object.keys(key)
        .map((k) => `"${k}"`)
        .join(", ");
    await sql`
        insert into ${sql(`public.${table}`)} ${sql(all)}
        on conflict (${sql.unsafe(conflict)}) do update set ${sql(Object.keys(fields).length ? fields : key)}
    `;
}

/** A person's profile row (timezone, units, hidden nutrients…), or null. */
export function getProfile(sql: SQL, userId: string) {
    return rowOf(sql, "profiles", { user_id: userId });
}

export function upsertProfile(
    sql: SQL,
    userId: string,
    fields: Record<string, unknown>,
): Promise<void> {
    return upsertRow(sql, "profiles", { user_id: userId }, fields);
}

/** A person's nutrition goals row, or null. */
export function getNutritionGoals(sql: SQL, userId: string) {
    return rowOf(sql, "nutrition_goals", { user_id: userId });
}

export function upsertNutritionGoals(
    sql: SQL,
    userId: string,
    fields: Record<string, unknown>,
): Promise<void> {
    return upsertRow(sql, "nutrition_goals", { user_id: userId }, fields);
}

export type SeedIngredient = {
    name: string;
    /** The shown name when it differs from the food's (`name` names the food). */
    displayName?: string;
    amount?: number | null;
    unit?: string | null;
    note?: string | null;
    /** The food the line points at; a new food named `name` when absent. */
    foodId?: string;
};

/**
 * A recipe with its ingredient lines. `draft` makes it an imported draft (as
 * an import from pasted text leaves it): unverified, expiring in 7 days, with
 * an import row carrying `unresolvedLines`.
 */
export async function seedRecipe(
    sql: SQL,
    householdId: string,
    creatorId: string,
    opts: {
        name: string;
        yieldPortions?: number;
        instructions?: string | null;
        notes?: string | null;
        tags?: string[];
        sourceUrl?: string | null;
        ingredients?: SeedIngredient[];
        draft?: { text?: string; unresolvedLines?: string[] };
    },
): Promise<{ id: string; ingredientIds: string[] }> {
    const id = crypto.randomUUID();
    const draft = opts.draft;
    await sql`
        insert into public.recipes (
            id, household_id, creator_id, name, yield_portions, instructions,
            notes, tags, source_url, verification, draft_expires_at
        )
        values (
            ${id}, ${householdId}, ${creatorId}, ${opts.name},
            ${opts.yieldPortions ?? 1}, ${opts.instructions ?? null},
            ${opts.notes ?? null}, ${sql.array(opts.tags ?? [], "text")},
            ${opts.sourceUrl ?? null},
            ${draft ? "unverified" : "verified"},
            ${draft ? new Date(Date.now() + 7 * 86_400_000).toISOString() : null}
        )
    `;
    const ingredientIds: string[] = [];
    for (const [i, line] of (opts.ingredients ?? []).entries()) {
        const foodId =
            line.foodId ?? (await foodNamed(sql, householdId, line.name));
        const [row] = await sql`
            insert into public.recipe_ingredients (
                household_id, recipe_id, kind, display_name, amount, unit,
                sort_order, food_id, note
            )
            values (
                ${householdId}, ${id}, ${"food"}, ${line.displayName ?? line.name},
                ${line.amount ?? null}, ${line.unit ?? null}, ${i}, ${foodId},
                ${line.note ?? null}
            )
            returning id::text as id
        `;
        ingredientIds.push(row.id as string);
    }
    if (draft) {
        await sql`
            insert into public.recipe_imports (
                recipe_id, household_id, source_kind, source_text,
                source_text_origin, unresolved_lines
            )
            values (
                ${id}, ${householdId}, ${"text"}, ${draft.text ?? "pasted"},
                ${"pasted"}, ${JSON.stringify(draft.unresolvedLines ?? [])}::jsonb
            )
        `;
    }
    return { id, ingredientIds };
}

/** The household's live food named `name` (case-insensitive), made when missing. */
export async function foodNamed(
    sql: SQL,
    householdId: string,
    name: string,
): Promise<string> {
    const [found] = await sql`
        select id::text as id from public.foods
        where household_id = ${householdId}
          and normalized_name = ${name.trim().toLowerCase()}
          and archived_at is null
        limit 1
    `;
    if (found) return found.id as string;
    return seedFood(sql, householdId, { name });
}

/** A recipe's base ingredient lines, in order, as the TS store listed them. */
export async function recipeIngredients(sql: SQL, recipeId: string) {
    const rows: any[] = await sql`
        select id::text as id, food_id::text as food_id, kind, display_name,
            amount::float8 as amount, unit, note, sort_order
        from public.recipe_ingredients
        where recipe_id = ${recipeId}
        order by sort_order, created_at, id
    `;
    return rows.map((row: any) => ({
        id: row.id as string,
        recipeId,
        foodId: row.food_id as string,
        kind: row.kind as string,
        displayName: row.display_name as string,
        quantity:
            row.amount === null
                ? null
                : {
                      amount: Number(row.amount),
                      unit: row.unit as string | null,
                  },
        note: (row.note ?? null) as string | null,
        sortOrder: Number(row.sort_order),
    }));
}

/** A draft's lines the import could not read. */
export async function unresolvedLines(
    sql: SQL,
    recipeId: string,
): Promise<string[]> {
    const [row] = await sql`
        select unresolved_lines from public.recipe_imports where recipe_id = ${recipeId}
    `;
    return (row?.unresolved_lines ?? []) as string[];
}

/** A grocery line (the row the list shows). */
export async function seedGroceryLine(
    sql: SQL,
    line: {
        householdId: string;
        storeId: string;
        sectionId: string;
        foodId: string;
        displayName: string;
        amount: number;
        unit: string;
        checked?: boolean;
        note?: string | null;
        source?: string;
    },
): Promise<string> {
    const [row] = await sql`
        insert into public.grocery_lines (
            household_id, store_id, section_id, kind, display_name, amount,
            unit, checked, food_id, source, note
        )
        values (
            ${line.householdId}, ${line.storeId}, ${line.sectionId}, ${"food"},
            ${line.displayName}, ${line.amount}, ${line.unit}, ${line.checked ?? false},
            ${line.foodId}, ${line.source ?? "manual"}, ${line.note ?? null}
        )
        returning id::text as id
    `;
    return row.id as string;
}
