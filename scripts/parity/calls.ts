// Every call the parity recorder makes, in order. Plain data: the goldens keep
// these specs and the Python api's replay resolves them against its own frozen
// clock (see README.md for the four `$` forms).
//
// For every tool there is at least one call that succeeds ("ok") and one that
// is refused ("refused": a tool error, a protocol error, or a permission
// refusal). The recorder checks each call went the way it says.
//
// State carries from call to call (a later call reads what an earlier one
// wrote), so the order is part of the recording. Reads of the seed come
// first, writes follow in the order a household would do them, and the
// destructive ones that remove a person's data come last.

export type Json =
    null | boolean | number | string | Json[] | { [key: string]: Json };

export type Actor = "owner" | "admin" | "member" | "household" | "nohome";

/**
 * ok: the tool did it. refused: a tool error or a protocol error (isError, or a
 * JSON-RPC error). declined: a normal answer that says no.
 */
export type Expect = "ok" | "refused" | "declined";

export type CallSpec = {
    tool: string;
    as: Actor;
    expect: Expect;
    args: Json;
    /**
     * Names to keep from this call for later calls: a dotted path into its
     * structuredContent, or `{ text }`, a regular expression whose first group
     * is read from the result's text (a tool that names an id only in its text).
     */
    save?: Record<string, string | { text: string }>;
    /** "off" runs the call with every flag at production's default (sharing off). */
    flags?: "on" | "off";
    /**
     * The delete switches of Settings › AI connections the call runs under.
     * The seed has the household's switch On, the owner's own On and every
     * other person's Off. `household: "off"` is the owner's household-wide
     * "Any agent can delete" turned Off; `person: "on"` is the acting person's
     * own "Your agents can delete" turned On (a member or admin, whom the seed
     * has Off). Each holds for this call only: the recorder sets it before the
     * call's first snapshot and puts the seed's value back after its last, so
     * the rows a call changes never include it.
     */
    switches?: { household?: "off"; person?: "on" };
    note?: string;
};

type Opts = Partial<
    Pick<CallSpec, "as" | "save" | "flags" | "switches" | "note">
>;

const id = (kind: string, n: number): Json => ({ $id: [kind, n] });
const date = (n: number): Json => ({ $date: n });
const iso = (secs: number): Json => ({ $iso: secs });
const ref = (name: string): Json => ({ $ref: name });
// An id no row has.
const MISSING = id("food", 99999);

export const CALLS: CallSpec[] = [];
const add = (
    tool: string,
    expect: Expect,
    args: Json,
    opts: Opts = {},
): void => {
    CALLS.push({ tool, as: opts.as ?? "owner", expect, args, ...opts });
};
const ok = (tool: string, args: Json, opts?: Opts) =>
    add(tool, "ok", args, opts);
const no = (tool: string, args: Json, opts?: Opts) =>
    add(tool, "refused", args, opts);
const declined = (tool: string, args: Json, opts?: Opts) =>
    add(tool, "declined", args, opts);

// ---------- reads of the seed ----------
ok("get_current_time", {});
no("get_current_time", {}, { as: "household" });
ok("get_profile", {});
ok("get_profile", { user_id: id("user", 1) }, { as: "household" });
no("get_profile", {}, { as: "household" });
ok("get_meals", { date: date(0) });
ok("get_meals", { from: date(-3), to: date(0) }, { as: "member" });
no("get_meals", { date: "not-a-date" });
ok("search_meals", { queries: ["chicken", "pasta"], days: 30 });
no("search_meals", { queries: [] });
ok("get_nutrition_summary", { start_date: date(-3), end_date: date(0) });
declined("get_nutrition_summary", { start_date: date(0), end_date: date(-3) });
no("get_nutrition_summary", { start_date: "soon", end_date: date(0) });
ok("get_goal_progress", { date: date(0) });
no("get_goal_progress", { date: "someday" });
ok("get_trends", { days: 7 });
no("get_trends", { days: 0 });
ok("get_meal_patterns", { days: 14 });
no("get_meal_patterns", { days: -1 });
ok("get_water", { date: date(-1) });
no("get_water", { from: date(0) });
ok("get_weight", { from: date(-30), to: date(0) });
no("get_weight", { date: "yesterday-ish" });
ok("get_weight_trends", { days: 30 });
no("get_weight_trends", { days: 0 });
ok("get_fridge", {});
no("get_fridge", {}, { as: "nohome" });
ok("list_expiring", { days: 7 });
declined("list_expiring", { days: 0 });
ok("list_grocery_lines", {});
no("list_grocery_lines", {}, { as: "nohome" });
ok("list_usuals", {});
no("list_usuals", {}, { as: "nohome" });
ok("list_stores", {});
no("list_stores", {}, { as: "nohome" });
ok("list_recipes", {});
ok("list_recipes", { verification: "unverified" });
ok(
    "list_recipes",
    { filters: ["cookable", "quick"], query: "rice" },
    { as: "member" },
);
no("list_recipes", { verification: "half-baked" });
ok("get_recipe", { id: id("recipe", 1) });
ok("get_recipe", { id: id("recipe", 1), member_id: id("user", 3) });
ok("get_recipe", { id: id("recipe", 4) });
no("get_recipe", { id: id("recipe", 99999) });
ok("get_week_plan", {});
ok("get_week_plan", { from: date(3) });
no("get_week_plan", { from: "next-ish" });
ok("get_household_rules", {});
no("get_household_rules", {}, { as: "nohome" });
ok("search_food", { query: "eggs" });
no("search_food", { query: "" });
ok("get_food", { food_id: id("food", 15) });
no("get_food", { food_id: MISSING });
ok("convert_quantity", { amount: 2, unit: "cup", to_unit: "ml" });
ok("convert_quantity", {
    amount: 3,
    unit: "each",
    to_unit: "g",
    food_id: id("food", 1),
});
declined("convert_quantity", { amount: 1, unit: "cup", to_unit: "g" });
no("convert_quantity", { amount: 1, unit: "cup" });
ok("list_notices", {});
ok("list_notices", { bucket: "personal", include_snoozed: true });
no("list_notices", { bucket: "nowhere" });
ok("get_notification_settings", {});
no("get_notification_settings", {}, { as: "nohome" });
ok("list_members", {});
no("list_members", {}, { as: "nohome" });
ok("get_household_config", {});
ok("get_household_config", {}, { as: "admin" });
no("get_household_config", {}, { as: "nohome" });
ok("get_household_digest", {});
no("get_household_digest", { week_of: "last-ish" });
ok("rate_product", { food_id: id("food", 15) });
no("rate_product", {});
ok("lookup_barcode", { barcode: "0096619000013" });
declined("lookup_barcode", { barcode: "000" });
no("lookup_barcode", {});
ok("start_meal_import", {});
no("start_meal_import", {}, { as: "household" });
ok("export_all_data", {});
no("export_all_data", {}, { as: "household" });

// ---------- profile and settings ----------
// Each setting is called with a value the seed does not have, then put back:
// a call that sets what is already set writes nothing a port could miss.
ok("set_timezone", { timezone: "Europe/London" }); // the seed: America/New_York
ok("set_timezone", { timezone: "America/New_York" });
no("set_timezone", { timezone: "Mars/Olympus" });
ok("set_weight_unit", { unit: "kg" });
no("set_weight_unit", { unit: "stone" });
ok("set_widget_display", { enabled: false }); // the seed: on
ok("set_widget_display", { enabled: true });
no("set_widget_display", {});
// The seed: tracking on, in US drinks. The flag is switched off and on again,
// so a port that never writes it is seen; each unit call leaves it on.
ok("set_alcohol_tracking", { enabled: false });
ok("set_alcohol_tracking", { enabled: true, drink_unit: "uk" });
ok("set_alcohol_tracking", { enabled: true, drink_unit: "us" });
no("set_alcohol_tracking", { enabled: true, drink_unit: "pint" });
ok("set_nutrition_goals", {
    daily_calories: 2300,
    daily_protein_g: 160,
    goal_name: "Lean bulk",
});
ok("set_nutrition_goals", { date: date(1), daily_calories: 2000 });
no("set_nutrition_goals", { daily_calories: -5 });

// ---------- water and weight ----------
ok(
    "log_water",
    { amount_ml: 300, logged_at: iso(-60), idempotency_key: "parity-water-1" },
    { save: { water: { text: "\\[id: ([0-9a-f-]{36})\\]" } } },
);
ok(
    "log_water",
    { amount_ml: 250, user_id: id("user", 1) },
    { as: "household" },
);
no("log_water", { amount_ml: 0 });
ok(
    "log_weight",
    {
        weight: 82.5,
        unit: "kg",
        logged_at: iso(-120),
        idempotency_key: "parity-weight-1",
    },
    { save: { weight: { text: "\\[id: ([0-9a-f-]{36})\\]" } } },
);
no("log_weight", { weight: -1 });
ok("update_weight", {
    id: ref("weight"),
    weight: 82.4,
    unit: "kg",
    notes: "after breakfast",
});
no("update_weight", { id: MISSING, weight: 80 });
ok("delete_weight", { id: ref("weight") });
no("delete_weight", { id: id("weight", 4) }, { as: "member" });
ok("delete_water", { id: ref("water") });
declined("delete_water", { id: MISSING });

// ---------- meals ----------
ok(
    "log_meal",
    {
        description: "Greek yogurt with honey",
        meal_type: "snack",
        calories: 180,
        protein_g: 15,
        carbs_g: 24,
        fat_g: 4,
        fiber_g: 0,
        sugar_g: 20,
        logged_at: iso(-3600),
        notes: "parity",
        idempotency_key: "parity-meal-1",
    },
    { save: { meal: { text: "\\[id: ([0-9a-f-]{36})\\]" } } },
);
ok(
    "log_meal",
    {
        description: "Boiled eggs",
        meal_type: "breakfast",
        logged_at: iso(-1800),
        items: [{ food_id: id("food", 1), amount: 2, unit: "each" }],
    },
    { save: { eggMeal: { text: "\\[id: ([0-9a-f-]{36})\\]" } } },
);
no("log_meal", { description: "Brunch", meal_type: "brunch" });
declined("log_meal", {
    description: "Egg salad",
    meal_type: "lunch",
    items: [{ name: "Egg", amount: 2, unit: "each" }],
    on_similar: "ask",
});
ok("update_meal", {
    id: ref("meal"),
    calories: 200,
    notes: "with extra honey",
});
no("update_meal", { id: MISSING, calories: 100 });
ok("log_recipe_portion", {
    recipe_id: id("recipe", 1),
    portions: 1,
    meal_type: "dinner",
});
no("log_recipe_portion", { recipe_id: id("recipe", 4), portions: 1 });
ok("bulk_import_meals", {
    meals: [
        {
            source_line: 1,
            description: "Imported toast",
            logged_at: iso(-7200),
            calories: 150,
            protein_g: 5,
            carbs_g: 25,
            fat_g: 3,
            meal_type: "snack",
        },
    ],
    expected_row_count: 1,
    dry_run: true,
});
ok("bulk_import_meals", {
    meals: [
        {
            source_line: 1,
            description: "Imported toast",
            logged_at: iso(-7200),
            calories: 150,
            protein_g: 5,
            carbs_g: 25,
            fat_g: 3,
            meal_type: "snack",
        },
    ],
    expected_row_count: 1,
});
declined("bulk_import_meals", {
    meals: [{ source_line: 1, description: "Bad", calories: -1 }],
    expected_row_count: 5,
});
ok("delete_meal", { id: ref("eggMeal") });
no("delete_meal", { id: id("meal", 1) }, { as: "member" });

// ---------- foods ----------
ok(
    "upsert_food",
    {
        name: "Greek yogurt",
        kind: "food",
        default_unit: "g",
        calories: 97,
        protein_g: 9,
        carbs_g: 4,
        fat_g: 5,
        on_similar: "create",
    },
    { save: { yogurt: "id" } },
);
ok(
    "upsert_food",
    {
        name: "Greek yoghurt",
        kind: "food",
        default_unit: "g",
        calories: 97,
        on_similar: "create",
        new_food: true,
    },
    { save: { yoghurt: "id" } },
);
ok("upsert_food", { food_id: id("food", 12), calories: 53 });
declined("upsert_food", { name: "Egg", kind: "food", on_similar: "ask" });
no("upsert_food", { food_id: MISSING, name: "Ghost" });
ok("merge_foods", { keep_id: ref("yogurt"), drop_id: ref("yoghurt") });
no("merge_foods", { keep_id: MISSING, drop_id: id("food", 3) });
ok("set_usual_product", {
    food_id: id("food", 2),
    product_food_id: id("food", 16),
    store_id: id("store", 2),
    amount: 1000,
    unit: "ml",
});
no("set_usual_product", { food_id: MISSING, product_food_id: null });
// Food 16 is already a product of food 2 in the seed: link a food nothing else
// uses, then unlink it.
ok("link_product", {
    product_food_id: id("food", 19),
    food_id: id("food", 10),
});
ok("link_product", { product_food_id: id("food", 19), food_id: null });
no("link_product", { product_food_id: MISSING, food_id: id("food", 2) });
ok("remove_usual", { food_id: id("food", 2) });
no("remove_usual", { food_id: id("food", 1) }, { as: "member" });

// ---------- stores ----------
ok(
    "create_store",
    { name: "Aldi", sections: ["Produce", "Dairy"] },
    { save: { store: "id" } },
);
no("create_store", { name: "" });
ok("update_store", { id: ref("store"), name: "Aldi Nord" });
no("update_store", { id: MISSING, name: "Nowhere" });
ok("set_store_sections", {
    store_id: ref("store"),
    add: ["Frozen"],
    rename: [{ section: "Dairy", name: "Dairy and eggs" }],
});
no("set_store_sections", { store_id: MISSING, add: ["Frozen"] });
ok("reorder_stores", {
    ordered_ids: [id("store", 2), id("store", 1), ref("store")],
});
no("reorder_stores", { ordered_ids: [MISSING] });

// ---------- fridge and groceries ----------
ok("add_fridge_location", { name: "Garage fridge" }, { save: { place: "id" } });
no("add_fridge_location", { name: "" });
ok(
    "add_fridge_item",
    {
        location_id: id("location", 1),
        kind: "food",
        name: "Greek yogurt",
        amount: 500,
        unit: "g",
        on_similar: "create",
    },
    { save: { item: "id" } },
);
ok(
    "add_fridge_item",
    {
        location_id: id("location", 1),
        kind: "food",
        food_id: id("food", 12),
        amount: 6,
        unit: "each",
    },
    { save: { item2: "id" } },
);
no("add_fridge_item", {
    location_id: MISSING,
    kind: "food",
    name: "Ghost",
    amount: 1,
});
ok("update_fridge_item", { id: ref("item"), amount: 400 });
no("update_fridge_item", { id: MISSING, amount: 1 });
ok("eat_fridge_item", {
    id: id("fridge", 8),
    amount: 100,
    meal_type: "dinner",
});
no("eat_fridge_item", { id: MISSING });
ok("discard_fridge_item", { id: id("fridge", 5) });
no("discard_fridge_item", { id: MISSING });
ok("move_fridge_items", {
    ids: [id("fridge", 6)],
    location_id: id("location", 3),
});
no("move_fridge_items", { ids: [MISSING], location_id: id("location", 1) });
ok(
    "add_grocery_line",
    {
        store_id: id("store", 1),
        kind: "food",
        name: "Bananas",
        amount: 6,
        unit: "each",
        on_similar: "create",
    },
    { save: { line: "id" } },
);
ok("add_grocery_line", {
    store_id: id("store", 1),
    kind: "food",
    food_id: id("food", 9),
    amount: 500,
    unit: "g",
});
no("add_grocery_line", { kind: "food", name: "Zzz", amount: -1 });
ok("check_grocery_line", { id: id("line", 1), checked: true });
no("check_grocery_line", { id: MISSING });
ok("update_grocery_line", { id: id("line", 3), amount: 750, note: "extra" });
declined("update_grocery_line", { id: MISSING, amount: 1 });
ok("move_grocery_lines", {
    line_ids: [id("line", 5)],
    store_id: id("store", 1),
    section: "Other",
});
declined("move_grocery_lines", {
    line_ids: [MISSING],
    store_id: id("store", 1),
});
ok("put_away_grocery_lines", {
    line_ids: [id("line", 2)],
    location_id: id("location", 1),
});
declined("put_away_grocery_lines", { line_ids: [MISSING] });
ok("clear_checked_grocery_lines", {});
no("clear_checked_grocery_lines", {}, { as: "member" });
ok("delete_grocery_line", { id: ref("line") });
no("delete_grocery_line", { id: id("line", 3) }, { as: "member" });
ok("delete_grocery_lines", { ids: [id("line", 4)] });
no("delete_grocery_lines", { ids: [id("line", 3)] }, { as: "member" });
ok("clear_grocery_list", { store_id: id("store", 2) });
no("clear_grocery_list", {}, { as: "member" });
ok("delete_fridge_item", { id: ref("item") });
no("delete_fridge_item", { id: id("fridge", 7) }, { as: "member" });
no("delete_fridge_item", { id: id("fridge", 7) }, { as: "admin" });
ok("delete_fridge_items", { ids: [ref("item2")] });
no("delete_fridge_items", { ids: [id("fridge", 7)] }, { as: "member" });
ok("delete_fridge_location", { id: ref("place") });
no("delete_fridge_location", { id: id("location", 3) }, { as: "member" });
ok("delete_store", { id: ref("store"), lines: "delete" });
no("delete_store", { id: id("store", 1) }, { as: "member" });

// ---------- recipes ----------
ok(
    "create_recipe",
    {
        name: "Overnight oats",
        yield_portions: 2,
        instructions: "Mix and chill.",
        tags: ["breakfast"],
        prep_minutes: 5,
    },
    { save: { recipe: "id" } },
);
no("create_recipe", { name: "", yield_portions: 0 });
ok(
    "add_recipe_ingredient",
    {
        recipe_id: ref("recipe"),
        name: "Rolled oats",
        amount: 80,
        unit: "g",
        on_similar: "create",
    },
    { save: { ing: "ingredient.id" } },
);
ok(
    "add_recipe_ingredient",
    {
        recipe_id: ref("recipe"),
        food_id: id("food", 2),
        amount: 240,
        unit: "ml",
    },
    { save: { ing2: "ingredient.id" } },
);
no("add_recipe_ingredient", {
    recipe_id: MISSING,
    name: "Ghost",
    amount: 1,
    unit: "g",
});
ok("update_recipe_ingredient", {
    recipe_id: ref("recipe"),
    ingredient_id: ref("ing"),
    amount: 90,
});
no("update_recipe_ingredient", {
    recipe_id: ref("recipe"),
    ingredient_id: MISSING,
    amount: 1,
});
ok("reorder_recipe_ingredients", {
    recipe_id: ref("recipe"),
    ingredient_ids: [ref("ing2"), ref("ing")],
});
no("reorder_recipe_ingredients", {
    recipe_id: ref("recipe"),
    ingredient_ids: [MISSING],
});
ok("update_recipe", {
    id: ref("recipe"),
    notes: "Use almond milk to make it vegan.",
});
no("update_recipe", { id: MISSING, notes: "x" });
ok("set_recipe_portion", {
    recipe_id: id("recipe", 1),
    member_id: id("user", 2),
    portion_count: 2,
});
no("set_recipe_portion", {
    recipe_id: id("recipe", 1),
    member_id: id("user", 2),
    portion_count: 0,
});
ok("set_recipe_variant", {
    recipe_id: id("recipe", 3),
    member_id: id("user", 3),
    action: "remove",
    ingredient_id: id("ingredient", 12),
});
no("set_recipe_variant", {
    recipe_id: id("recipe", 3),
    member_id: id("user", 3),
    action: "remove",
});
ok("clear_recipe_variant", {
    recipe_id: id("recipe", 3),
    member_id: id("user", 3),
});
no("clear_recipe_variant", { recipe_id: MISSING, member_id: id("user", 3) });
ok("add_recipe_to_grocery", {
    recipe_id: id("recipe", 2),
    store_id: id("store", 2),
    total_portions: 2,
});
no("add_recipe_to_grocery", {
    recipe_id: id("recipe", 4),
    store_id: id("store", 2),
});
ok("cook_recipe", {
    recipe_id: id("recipe", 2),
    total_portions: 2,
    deduct_stock: true,
    log_meals: true,
    meal_type: "dinner",
});
no("cook_recipe", { recipe_id: id("recipe", 4), total_portions: 2 });
ok("remove_recipe_ingredient", {
    recipe_id: ref("recipe"),
    ingredient_id: ref("ing2"),
});
no("remove_recipe_ingredient", {
    recipe_id: ref("recipe"),
    ingredient_id: MISSING,
});
ok(
    "import_recipe_from_text",
    {
        text: "Quick guac\n2 avocados\n1 lime\n1 pinch salt\nMash everything together.",
        name: "Quick guac",
        yield_portions: 2,
        instructions: "Mash everything together.",
        ingredients: [
            { name: "Avocado", amount: 2, unit: "each", new_food: true },
            { name: "Lime", amount: 1, unit: "each", new_food: true },
            { name: "Salt", amount: 1, unit: "pinch", new_food: true },
        ],
        on_similar: "create",
    },
    { save: { draft: "recipe.id" } },
);
no("import_recipe_from_text", { text: "" });
// A check of a draft whose problems are already recorded writes nothing; the
// draft the seed holds still has an unresolved line, which resolved_lines removes.
ok("verify_recipe", { recipe_id: ref("draft") });
declined("verify_recipe", { recipe_id: MISSING });
ok("verify_recipe", {
    recipe_id: id("recipe", 4),
    resolved_lines: ["4 cloves garlic, minced"],
});
ok("save_recipe", { recipe_id: ref("draft") });
no("save_recipe", { recipe_id: MISSING });
ok(
    "import_recipe_from_url",
    {
        url: "https://www.instagram.com/p/PARITY1/",
        text: "Garlic butter shrimp\n1 lb shrimp\n4 cloves garlic\n2 tbsp butter\nSear the shrimp, add garlic and butter.",
        credit: "@parity",
    },
    { save: { draft2: "recipe_id" } },
);
declined("import_recipe_from_url", { url: "not a link" });
ok("discard_recipe_draft", { recipe_id: id("recipe", 4) });
no("discard_recipe_draft", { recipe_id: id("recipe", 1) });

// ---------- plan ----------
ok(
    "plan_recipe",
    {
        recipe_id: id("recipe", 3),
        date: date(3),
        slot: "breakfast",
        servings: 2,
    },
    { save: { planned: "plan.plan_id" } },
);
no("plan_recipe", {
    recipe_id: id("recipe", 4),
    date: date(3),
    slot: "dinner",
});
ok("update_plan", { plan_id: ref("planned"), servings: 3 });
no("update_plan", { plan_id: MISSING, servings: 1 });
ok("add_plan_missing_to_groceries", {});
no("add_plan_missing_to_groceries", { from: "later" });
ok("unplan_recipe", { plan_id: ref("planned"), scope: "day" });
no("unplan_recipe", { plan_id: MISSING });

// ---------- rules ----------
ok("set_household_rules", {
    store_rules: [
        { store_id: id("store", 1), body: "Buy eggs in 5 dozen packs" },
    ],
    person: [
        {
            user_id: id("user", 1),
            rules: ["No dairy after 8pm"],
            dislikes: ["Olives"],
            allergens: [],
        },
    ],
});
no(
    "set_household_rules",
    { person: [{ user_id: id("user", 1), rules: ["Only salad"] }] },
    { as: "member" },
);

// ---------- notices ----------
ok("dismiss_notice", { notification_id: id("notification", 1), scope: "me" });
no("dismiss_notice", { notification_id: MISSING });
ok("snooze_notice", {
    notification_id: id("notification", 3),
    until: iso(86400),
});
no("snooze_notice", { notification_id: id("notification", 3), until: "never" });
ok("mark_notices_read", { notification_ids: [id("notification", 5)] });
no("mark_notices_read", {});
ok("set_notification_settings", { kind: "running_low", enabled: false });
no("set_notification_settings", { kind: "allergens", enabled: false });

// ---------- sharing (flag mcp-share-links) ----------
ok(
    "create_share_link",
    { kind: "recipe", target_id: id("recipe", 1), expires_in_days: 7 },
    { save: { share: "id" } },
);
no("create_share_link", { kind: "recipe" });
no(
    "create_share_link",
    { kind: "recipe", target_id: id("recipe", 1) },
    { flags: "off" },
);
ok("list_share_links", {});
no("list_share_links", {}, { flags: "off" });
ok("revoke_share_link", { id: ref("share") });
no("revoke_share_link", { id: MISSING });
ok("import_shared_recipe", {
    document: JSON.stringify({
        version: 1,
        name: "Lentil soup",
        portions: 4,
        instructions: "1. Rinse.\n2. Simmer.",
        tags: ["dinner"],
        ingredients: [
            {
                food_name: "Red lentils",
                amount: 300,
                unit: "g",
                food: {
                    calories: 352,
                    protein_g: 24.6,
                    carbs_g: 63,
                    fat_g: null,
                    fiber_g: 10.7,
                    sugar_g: 2,
                    saturated_fat_g: 0.4,
                    alcohol_g: null,
                    caffeine_mg: null,
                    grams_per_ml: 0.85,
                    grams_per_each: null,
                },
            },
        ],
    }),
});
declined("import_shared_recipe", { document: "not json" });

// ---------- household ----------
ok("update_household_config", {
    name: "Parity Home",
    plurals_same_food: true,
    timezone: "America/New_York",
});
no("update_household_config", { name: "Hijacked" }, { as: "member" });
ok("get_household_digest", {}, { note: "after the week's writes" });

// ---------- who may act for whom ----------
// The person rule (mcp/shared.ts: actorUserId, writeUserId, ownPersonId):
//   - a person's own token reads any member of its household (a peer read) and
//     writes only for itself; naming anyone else is refused (oauth_mismatch);
//   - the household's bot token has no person of its own: every call names one
//     (user_id), it reads any member, and it writes only for the owner;
//   - target_member (11 tools) names only the person the agent acts for.
// Each call below is valid in every way but the person it names, and names a
// row of that person where it needs one, so a port that skips the rule would
// do the write and the golden would show it. Nothing here changes a row but
// export_all_data for Mia (the archive it stores) and the two "ok" writes at
// the end (the bot's log_water for the owner is above, with the other
// household calls).
const ALICE = id("user", 1); // the owner
const MIA = id("user", 3); // a member
const NOBODY = id("user", 4); // signed up, in no household
const GHOST = id("user", 99999); // nobody

// The member's own data, which the owner's differs from: her meals, water,
// weight, goals, time zone and settings.
const PERSON_READS: [tool: string, args: Record<string, Json>][] = [
    ["get_meals", { date: date(0) }],
    ["get_water", { date: date(0) }],
    ["get_weight", { from: date(-30), to: date(0) }],
    ["get_goal_progress", { date: date(0) }],
    ["get_nutrition_summary", { start_date: date(-3), end_date: date(0) }],
    ["get_trends", { days: 7 }],
    ["get_meal_patterns", { days: 14 }],
    ["get_weight_trends", { days: 30 }],
    ["search_meals", { queries: ["oatmeal"], days: 30 }],
    ["get_profile", {}],
    ["get_current_time", {}],
    ["rate_product", { food_id: id("food", 15) }],
];
for (const [tool, args] of PERSON_READS) {
    // The bot reads a member it names; the owner reads her as a peer.
    ok(tool, { ...args, user_id: MIA }, { as: "household" });
    ok(tool, { ...args, user_id: MIA }, { as: "owner" });
}
// lookup_barcode takes user_id the way a write does: the bot may name a member,
// a person's own token only itself.
ok(
    "lookup_barcode",
    { barcode: "0096619000013", user_id: MIA },
    { as: "household" },
);
no("lookup_barcode", { barcode: "0096619000013", user_id: MIA });
ok("get_meals", { date: date(0), user_id: ALICE }, { as: "member" });
ok("get_water", { date: date(0), user_id: ALICE }, { as: "member" });
// The bot must name someone, and someone in the household.
// export_all_data names its person the way a read does: the bot exports any
// member's data, a person's own token only her own.
ok("export_all_data", { user_id: MIA }, { as: "household" });
no("export_all_data", { user_id: MIA });
no("get_meals", { date: date(0) }, { as: "household" });
no("get_meals", { date: date(0), user_id: NOBODY }, { as: "household" });
no("get_water", { date: date(0), user_id: GHOST }, { as: "household" });
// A person's own token reaches household members only.
no("get_meals", { date: date(0), user_id: NOBODY });
no("get_water", { date: date(0), user_id: GHOST });
no("get_meals", { date: date(0), user_id: ALICE }, { as: "nohome" });

// Writes for someone else. Rows are the member's (meal 8, water 4, weight 4).
const PERSON_WRITES: [tool: string, args: Record<string, Json>][] = [
    [
        "log_meal",
        { description: "Parity snack", meal_type: "snack", calories: 100 },
    ],
    ["update_meal", { id: id("meal", 8), calories: 360 }],
    ["delete_meal", { id: id("meal", 8) }],
    [
        "bulk_import_meals",
        {
            meals: [
                {
                    source_line: 1,
                    description: "Imported toast",
                    logged_at: iso(-7200),
                    calories: 150,
                    meal_type: "snack",
                },
            ],
            expected_row_count: 1,
        },
    ],
    ["set_nutrition_goals", { daily_calories: 2100 }],
    ["log_water", { amount_ml: 200 }],
    ["delete_water", { id: id("water", 4) }],
    ["log_weight", { weight: 60, unit: "kg" }],
    ["update_weight", { id: id("weight", 4), weight: 60, unit: "kg" }],
    ["delete_weight", { id: id("weight", 4) }],
    ["log_recipe_portion", { recipe_id: id("recipe", 1), portions: 1 }],
    ["set_alcohol_tracking", { enabled: true }],
    ["set_timezone", { timezone: "Europe/London" }],
    ["set_weight_unit", { unit: "kg" }],
    ["set_widget_display", { enabled: false }],
    ["start_meal_import", {}],
];
// The tools that also take target_member.
const TARGET_MEMBER = new Set([
    "log_meal",
    "update_meal",
    "delete_meal",
    "bulk_import_meals",
    "set_nutrition_goals",
    "log_water",
    "delete_water",
    "log_weight",
    "update_weight",
    "delete_weight",
    "log_recipe_portion",
]);
for (const [tool, args] of PERSON_WRITES) {
    // The bot writes for the owner only.
    no(tool, { ...args, user_id: MIA }, { as: "household" });
    // A person's own token writes for that person only (oauth_mismatch).
    no(tool, { ...args, user_id: MIA });
    if (TARGET_MEMBER.has(tool)) {
        no(tool, { ...args, target_member: MIA });
        no(
            tool,
            { ...args, user_id: MIA, target_member: MIA },
            {
                as: "household",
            },
        );
    }
}
// Someone outside the household, by either token and either way of naming her.
no("log_water", { amount_ml: 100, user_id: NOBODY }, { as: "household" });
no("log_water", { amount_ml: 100, user_id: NOBODY });
no("log_water", { amount_ml: 100, target_member: NOBODY });
no("log_water", { amount_ml: 100, target_member: GHOST });
// user_id and target_member must agree.
no("log_water", { amount_ml: 100, user_id: ALICE, target_member: MIA });
no(
    "log_water",
    { amount_ml: 100, user_id: ALICE, target_member: MIA },
    { as: "household" },
);
// The person the agent acts for is allowed, by either name; the bot acts for the owner.
ok("log_water", { amount_ml: 150, target_member: ALICE });
ok(
    "log_meal",
    {
        description: "Household bot lunch",
        meal_type: "lunch",
        calories: 400,
        user_id: ALICE,
        target_member: ALICE,
    },
    { as: "household" },
);

// ---------- the household's delete switch Off ----------
// The owner's household-wide "Any agent can delete" (the household's
// agents.destructive_allowed) turned Off. The owner's own switch stays On and
// her role may do all of these, so the household's switch is the only thing
// left to refuse: every guarded tool (domain/permissions.ts TOOL_ACTIONS) must
// answer the switch's own text and change nothing, not even an agent_actions
// row. Each call is valid in every other way, on a row that is there, so a
// port that looks the row up first answers differently and fails the gate.
// First the rows a call needs that the earlier calls have used up.
ok(
    "upsert_food",
    {
        name: "Parity pickle A",
        kind: "food",
        default_unit: "g",
        calories: 11,
        on_similar: "create",
    },
    { save: { pickleA: "id" } },
);
ok(
    "upsert_food",
    {
        name: "Parity pickle B",
        kind: "food",
        default_unit: "g",
        calories: 12,
        on_similar: "create",
        new_food: true,
    },
    { save: { pickleB: "id" } },
);
ok(
    "add_grocery_line",
    {
        store_id: id("store", 1),
        kind: "food",
        name: "Parity line A",
        amount: 2,
        unit: "each",
        on_similar: "create",
    },
    { save: { offLine: "id" } },
);
ok(
    "add_grocery_line",
    {
        store_id: id("store", 1),
        kind: "food",
        name: "Parity line B",
        amount: 3,
        unit: "each",
        on_similar: "create",
    },
    { save: { offLine2: "id" } },
);
const HOUSEHOLD_OFF: Opts = { switches: { household: "off" } };
no("clear_checked_grocery_lines", {}, HOUSEHOLD_OFF);
no("clear_grocery_list", { store_id: id("store", 1) }, HOUSEHOLD_OFF);
no(
    "clear_recipe_variant",
    { recipe_id: id("recipe", 3), member_id: id("user", 3) },
    HOUSEHOLD_OFF,
);
no("delete_fridge_item", { id: id("fridge", 7) }, HOUSEHOLD_OFF);
no("delete_fridge_items", { ids: [id("fridge", 7)] }, HOUSEHOLD_OFF);
no("delete_fridge_location", { id: id("location", 3) }, HOUSEHOLD_OFF);
no("delete_grocery_line", { id: ref("offLine") }, HOUSEHOLD_OFF);
no("delete_grocery_lines", { ids: [ref("offLine")] }, HOUSEHOLD_OFF);
no("delete_meal", { id: id("meal", 1) }, HOUSEHOLD_OFF);
no("delete_recipe", { id: id("recipe", 1) }, HOUSEHOLD_OFF);
no("delete_store", { id: id("store", 1), lines: "delete" }, HOUSEHOLD_OFF);
no("delete_water", { id: id("water", 1) }, HOUSEHOLD_OFF);
no("delete_weight", { id: id("weight", 1) }, HOUSEHOLD_OFF);
no("discard_fridge_item", { id: id("fridge", 6) }, HOUSEHOLD_OFF);
no("discard_recipe_draft", { recipe_id: ref("draft2") }, HOUSEHOLD_OFF);
no(
    "dismiss_notice",
    { notification_id: id("notification", 5), scope: "everyone" },
    HOUSEHOLD_OFF,
);
no(
    "merge_foods",
    { keep_id: ref("pickleA"), drop_id: ref("pickleB") },
    HOUSEHOLD_OFF,
);
no(
    "move_fridge_items",
    { ids: [id("fridge", 1)], location_id: id("location", 2) },
    HOUSEHOLD_OFF,
);
no(
    "move_grocery_lines",
    { line_ids: [ref("offLine")], store_id: id("store", 2) },
    HOUSEHOLD_OFF,
);
no(
    "remove_recipe_ingredient",
    { recipe_id: id("recipe", 3), ingredient_id: id("ingredient", 9) },
    HOUSEHOLD_OFF,
);
no("remove_usual", { food_id: id("food", 1) }, HOUSEHOLD_OFF);
no(
    "reorder_stores",
    { ordered_ids: [id("store", 1), id("store", 2)] },
    HOUSEHOLD_OFF,
);
no("set_nutrition_goals", { daily_calories: null }, HOUSEHOLD_OFF);
no(
    "set_store_sections",
    { store_id: id("store", 1), add: ["Bakery"] },
    HOUSEHOLD_OFF,
);
no(
    "snooze_notice",
    { notification_id: id("notification", 2), until: iso(86400) },
    HOUSEHOLD_OFF,
);
no("unplan_recipe", { plan_id: id("plan", 2), scope: "day" }, HOUSEHOLD_OFF);
no("update_grocery_line", { id: ref("offLine"), amount: 5 }, HOUSEHOLD_OFF);
no("update_plan", { plan_id: id("plan", 4), servings: 5 }, HOUSEHOLD_OFF);
no(
    "update_store",
    { id: id("store", 1), name: "Costco Wholesale" },
    HOUSEHOLD_OFF,
);
// What an agent is told it may do follows the switch: nothing can be
// dismissed for everyone while it is Off.
ok("list_notices", {}, HOUSEHOLD_OFF);

// ---------- role rules: who may do what ----------
// domain/permissions.ts says which role holds which action; the tools ask in
// three places (the TOOL_ACTIONS guard, requireCan, callerManagerHouseholdId).
// Each rule is recorded both ways: refused to a role that lacks the right, let
// through for the lowest role that has it. The seed turns every person's own
// "Your agents can delete" Off but the owner's, so an admin or a member who is
// let through a guarded tool runs it with her switch On.
const ON: Opts = { switches: { person: "on" } };
// -- the managers' tools: a member is refused, an admin is let through
no("create_store", { name: "Member Mart" }, { as: "member" });
no(
    "update_store",
    { id: id("store", 1), name: "Costco Wholesale" },
    { as: "member" },
);
no(
    "reorder_stores",
    { ordered_ids: [id("store", 2), id("store", 1)] },
    { as: "member" },
);
no(
    "set_store_sections",
    { store_id: id("store", 1), add: ["Frozen"] },
    { as: "member" },
);
no(
    "set_household_rules",
    { store_rules: [{ store_id: id("store", 1), body: "Member's rule" }] },
    { as: "member" },
);
no(
    "dismiss_notice",
    { notification_id: id("notification", 6), scope: "everyone" },
    { as: "member" },
);
ok(
    "create_store",
    { name: "Admin Aldi", sections: ["Produce"] },
    { as: "admin", save: { adminStore: "id" } },
);
ok(
    "update_store",
    { id: ref("adminStore"), name: "Admin Aldi Nord" },
    { as: "admin", ...ON },
);
ok(
    "set_store_sections",
    { store_id: ref("adminStore"), add: ["Frozen"] },
    { as: "admin", ...ON },
);
ok(
    "reorder_stores",
    { ordered_ids: [id("store", 1), id("store", 2), ref("adminStore")] },
    { as: "admin", ...ON },
);
ok(
    "delete_store",
    { id: ref("adminStore"), lines: "delete" },
    { as: "admin", ...ON },
);
ok("update_household_config", { name: "Parity Home (admin)" }, { as: "admin" });
ok(
    "set_household_rules",
    { store_rules: [{ store_id: id("store", 1), body: "Admin's rule" }] },
    { as: "admin" },
);
// -- a person's rules: her own, or anyone's for an owner or an admin
ok(
    "set_household_rules",
    {
        person: [
            {
                user_id: id("user", 3),
                rules: ["Mia: no late snacks"],
                dislikes: ["Raisins"],
            },
        ],
    },
    { as: "admin" },
);
ok(
    "set_household_rules",
    { person: [{ user_id: id("user", 3), rules: ["Mia: oats on Mondays"] }] },
    { as: "member" },
);
// -- notifications: only the person's own; dismissing or snoozing for everyone
// is the managers'
no(
    "dismiss_notice",
    { notification_id: id("notification", 2) },
    { as: "member" },
);
no(
    "snooze_notice",
    { notification_id: id("notification", 5), until: iso(86400) },
    { as: "member" },
);
no(
    "mark_notices_read",
    { notification_ids: [id("notification", 2), id("notification", 5)] },
    { as: "member" },
);
no("dismiss_notice", { notification_id: id("notification", 6) });
no("snooze_notice", {
    notification_id: id("notification", 6),
    until: iso(86400),
});
no("mark_notices_read", { notification_ids: [id("notification", 6)] });
ok(
    "mark_notices_read",
    { notification_ids: [id("notification", 6)] },
    { as: "member" },
);
ok(
    "snooze_notice",
    { notification_id: id("notification", 6), until: iso(86400) },
    { as: "member" },
);
ok(
    "dismiss_notice",
    { notification_id: id("notification", 6), scope: "me" },
    { as: "member" },
);
ok(
    "list_notices",
    {},
    {
        as: "admin",
        ...ON,
        save: {
            adminNote: "notifications.0.id",
            adminNote2: "notifications.1.id",
        },
    },
);
ok(
    "dismiss_notice",
    { notification_id: ref("adminNote"), scope: "everyone" },
    { as: "admin", ...ON },
);
ok(
    "snooze_notice",
    { notification_id: ref("adminNote2"), until: iso(86400) },
    { as: "admin", ...ON },
);
// -- someone's own version of a recipe, and their portions: the owner's to
// change for others (the owner's calls are above)
no(
    "set_recipe_portion",
    { recipe_id: id("recipe", 1), member_id: id("user", 1), portion_count: 2 },
    { as: "member" },
);
no(
    "set_recipe_portion",
    { recipe_id: id("recipe", 1), member_id: id("user", 3), portion_count: 2 },
    { as: "admin" },
);
no(
    "set_recipe_variant",
    {
        recipe_id: id("recipe", 3),
        member_id: id("user", 1),
        action: "remove",
        ingredient_id: id("ingredient", 12),
    },
    { as: "member" },
);
no(
    "set_recipe_variant",
    {
        recipe_id: id("recipe", 3),
        member_id: id("user", 3),
        action: "remove",
        ingredient_id: id("ingredient", 12),
    },
    { as: "admin" },
);
no(
    "clear_recipe_variant",
    { recipe_id: id("recipe", 3), member_id: id("user", 1) },
    { as: "member" },
);
no(
    "clear_recipe_variant",
    { recipe_id: id("recipe", 3), member_id: id("user", 3) },
    { as: "admin" },
);
ok(
    "set_recipe_portion",
    {
        recipe_id: id("recipe", 1),
        member_id: id("user", 3),
        portion_count: 1.5,
    },
    { as: "member" },
);
// -- everyday actions every role holds: a member does them, with her switch On
ok("delete_water", { id: id("water", 4) }, { as: "member", ...ON });
ok("discard_fridge_item", { id: id("fridge", 3) }, { as: "member", ...ON });
ok("delete_grocery_line", { id: ref("offLine2") }, { as: "member", ...ON });
ok(
    "update_plan",
    { plan_id: id("plan", 4), servings: 3 },
    { as: "member", ...ON },
);
ok(
    "merge_foods",
    { keep_id: ref("pickleA"), drop_id: ref("pickleB") },
    { as: "member", ...ON },
);

// ---------- a person's own state: the admin and the member ----------
// What a tool answers follows the person: goals, drinks, nutrients she hides,
// cards in chat. The admin has no goals, tracks no alcohol and hides caffeine;
// the member has widgets off, a Chicago day and kilograms.
ok(
    "log_meal",
    {
        description: "Black coffee and toast",
        meal_type: "breakfast",
        calories: 140,
        protein_g: 4,
        carbs_g: 22,
        fat_g: 3,
        caffeine_mg: 80,
        logged_at: iso(-900),
    },
    { as: "admin", save: { adminMeal: { text: "\\[id: ([0-9a-f-]{36})\\]" } } },
);
ok(
    "update_meal",
    { id: ref("adminMeal"), calories: 150, notes: "with butter" },
    { as: "admin" },
);
ok(
    "get_nutrition_summary",
    { start_date: date(-3), end_date: date(0) },
    { as: "admin" },
);
ok("get_goal_progress", { date: date(0) }, { as: "admin" });
ok("get_trends", { days: 7 }, { as: "admin" });
ok("get_meals", { date: date(0) }, { as: "admin" });
ok("start_meal_import", {}, { as: "member" });
ok(
    "log_meal",
    {
        description: "Mia's cereal",
        meal_type: "breakfast",
        calories: 220,
        protein_g: 6,
        carbs_g: 40,
        fat_g: 4,
        logged_at: iso(-600),
    },
    { as: "member" },
);
ok("get_goal_progress", { date: date(0) }, { as: "member" });

// ---------- database errors, in the words of each adapter ----------
// A malformed or dangling id reaches Postgres, and the agent reads its error as
// `Failed to <context>: <message>` (Postgres's primary message, no DETAIL).
no("update_weight", { id: "nope", weight: 80, unit: "kg" });
no("set_household_rules", { store_rules: [{ store_id: "x", body: "hi" }] });
no("set_household_rules", { store_rules: [{ store_id: MISSING, body: "hi" }] });

// ---------- JavaScript's reading of odd values ----------
// What the TS tools take and refuse is JavaScript's: zod's z.coerce.number() is
// Number(), z.boolean() takes only true and false, a time is new Date(text),
// a date's parts are Number()s, a zone is one Intl knows, and Postgres refuses
// NUL. One call for each way an odd value is read.
// z.coerce.number(): an exponent, a hex literal and a one-item array are
// numbers; a digit separator is NaN; null is 0; a fraction is not an int.
ok("log_water", { amount_ml: "1e3" });
ok("log_water", { amount_ml: "0x10" });
ok("log_water", { amount_ml: [275] });
no("log_water", { amount_ml: "1_000" });
no("log_water", { amount_ml: null });
no("log_water", { amount_ml: 2.5 });
no("log_weight", { weight: "Infinity", unit: "kg" });
// z.boolean(): no "false", no 0.
no("set_widget_display", { enabled: "false" });
no("set_alcohol_tracking", { enabled: 0 });
no("set_notification_settings", { kind: "running_low", enabled: "false" });
// new Date(text): no fraction without seconds, no offset past 23:59; a local
// year 0-99 is 1900-1999, so 0050-01-01 is not a day.
no("log_water", { amount_ml: 100, logged_at: "2026-11-29T08:30.5Z" });
no("log_water", { amount_ml: 100, logged_at: "2026-11-29T10:00:00+24:00" });
no("log_weight", {
    weight: 80,
    unit: "kg",
    logged_at: "2026-11-29T08:30:00+25:00",
});
no("update_weight", {
    id: id("weight", 3),
    logged_at: "2026-11-29T08:30:00+05:60",
});
no("log_water", { amount_ml: 100, logged_at: "0050-01-01T00:00:00" });
// String(n): a weight past 1e21 prints with an exponent; one that overflows to
// Infinity grams is refused, not a crash.
no("log_weight", { weight: 1e21, unit: "kg" });
no("log_weight", { weight: 1e308, unit: "kg" });
// A date's parts are Number()s: hex, padding; the day after 9999-12-31 is
// +010000. (Days with no water, written so no part reads as a date: the text
// stays the same on any Monday.)
ok("get_water", { date: "2020-0x0B-29" });
ok("get_water", { date: " 2020-0x0B-29 " });
no("get_water", { date: "9999-0x0C-31" });
// Intl's zones: tz lists Factory, ICU refuses it.
no("set_timezone", { timezone: "Factory" });
// Text: Postgres refuses NUL; a lone surrogate is written, and hashed into the
// derived key, as U+FFFD.
no("log_water", { amount_ml: 100, notes: "a\u0000b" });
ok("log_water", { amount_ml: 100, notes: "a\ud800b" });
no("set_household_rules", {
    person: [{ user_id: ALICE, rules: ["no\u0000nuts"] }],
});

// JSON.parse keeps a lone surrogate: two dislikes that differ only in one are
// two rows (each written as U+FFFD), and a refusal echoes it as it came. (The
// date is not one, so the text stays the same on any Monday.)
ok("set_household_rules", {
    person: [{ user_id: ALICE, dislikes: ["Pea\ud800", "Pea\udc00"] }],
});
ok("set_household_rules", {
    person: [
        { user_id: ALICE, rules: ["Rule\ud800"], dislikes: ["Bean\ufffd"] },
    ],
});
ok("set_household_rules", {
    person: [{ user_id: ALICE, dislikes: ["Bean\udfff"] }],
});
no("set_timezone", { timezone: "Mars\ud800" });
no("log_water", { amount_ml: 100, logged_at: "2026-11-29T08:00\ud800" });
no("get_water", { date: "someday\ud800" });
// What leaves the process as U+FFFD (a key written to Postgres) dedupes as
// U+FFFD; a key read as JSON by Postgres (the guard's jsonb) is Postgres's.
ok("log_water", { amount_ml: 100, idempotency_key: "k\ud800" });
ok("log_water", { amount_ml: 100, idempotency_key: "k\udc00" });
no("delete_water", { id: "x\ud800" });

// ---------- household: the bot token, and text Postgres refuses ----------
// The household's bot token reads the members and the config and changes the
// config (then puts the name back); its delete_account refusal is the last call
// (below), so the two calls above it keep their ids. A NUL in the config's text
// is refused in the database's words, as the TS adapter words it.
ok("list_members", {}, { as: "household" });
ok("get_household_config", {}, { as: "household" });
ok("update_household_config", { name: "Bot Home" }, { as: "household" });
ok("update_household_config", { name: "Parity Home" }, { as: "household" });
no("update_household_config", { name: "N\u0000ul" });
no("update_household_config", { preferences: { budget: "lo\u0000w" } });

// ---------- foods: numbers sent as strings ----------
// convert_quantity, upsert_food and set_usual_product read their numbers with
// z.coerce.number(): a string number, "" (0) and true (1) are numbers, a
// nullable field keeps null, a required one reads null as 0, and a word is NaN.
ok("convert_quantity", { amount: "3", unit: "cup", to_unit: "ml" });
ok("convert_quantity", { amount: "", unit: "cup", to_unit: "ml" });
ok("convert_quantity", { amount: true, unit: "tbsp", to_unit: "ml" });
ok("convert_quantity", { amount: null, unit: "cup", to_unit: "ml" });
no("convert_quantity", { amount: "three", unit: "cup", to_unit: "ml" });
ok(
    "upsert_food",
    {
        name: "Strcal",
        default_unit: "g",
        calories: "212.50",
        protein_g: "",
        fat_g: true,
        grams_per_each: " 40 ",
        carbs_g: null,
        on_similar: "create",
    },
    { save: { strcal: "id" } },
);
ok("upsert_food", {
    food_id: ref("strcal"),
    usual_amount: "2",
    usual_unit: "kg",
    sugar_g: "1e1",
});
no("upsert_food", { food_id: ref("strcal"), fiber_g: "lots" });
ok("set_usual_product", {
    food_id: id("food", 1),
    product_food_id: id("food", 15),
    amount: "12",
    unit: "each",
});
no("set_usual_product", {
    food_id: id("food", 1),
    product_food_id: id("food", 15),
    amount: "",
});
ok("set_usual_product", {
    food_id: id("food", 1),
    product_food_id: id("food", 15),
    amount: true,
    unit: "each",
});
// An undo snapshot holds a number as JSON.stringify writes it: Coffee's
// grams_per_ml is numeric 1.0 in the seed, and its snapshot says 1.
ok("merge_foods", { keep_id: id("food", 18), drop_id: ref("strcal") });

// ---------- foods: a new name that may mean a food the household has ----------
// upsert_food with on_similar unset asks before it creates: the same words in
// another order, a name that holds a plain food's words, a word they share. A
// branded name is still asked about a shared word but not about the words it
// holds, so it is saved; a supply meets only supplies, so it is saved too.
declined("upsert_food", { name: "Breast chicken" });
declined("upsert_food", { name: "Large chicken breast" });
declined("upsert_food", { name: "White" });
declined("upsert_food", { name: "Chicken", brand: "Acme" });
declined("upsert_food", { name: "Towels", kind: "supply" });
ok("upsert_food", { name: "Large chicken breast", brand: "Acme" });
ok("upsert_food", { name: "Rice", kind: "supply" });
// Several candidates: at most three, by name within a rule, same words before
// contained names before word matches; an alias counts as a name in every rule,
// and a branded name meets the plain food whose name (or alias) it repeats.
declined("upsert_food", { name: "Egg tomato rice white bread" });
declined("upsert_food", { name: "Butter peanut" });
declined("upsert_food", { name: "Butt" });
ok("upsert_food", { name: "Rice white", new_food: true });
declined("upsert_food", { name: "Rice white", brand: "Acme" });
declined("upsert_food", { name: "Tomato", brand: "Acme" });
declined("upsert_food", { name: "Spinach", brand: "Acme" });

// ---------- recipes, the plan, cooking and portions, wider ----------
// Repeats, overlaps, moves and swaps; each person's version, read and cooked;
// the grocery list for named people; messy imports. Nothing here names Mia or
// acts as her (the admin stands in for "a member"), and nothing touches the
// owner's Overnight oats, so the removals below record what they did before.
const BEN = id("user", 2); // the admin
ok(
    "plan_recipe",
    {
        recipe_id: id("recipe", 2),
        date: date(1),
        slot: "lunch",
        repeat: "days",
        days: [2, 4],
    },
    { save: { pDays: "plan.plan_id" } },
);
ok(
    "plan_recipe",
    {
        recipe_id: id("recipe", 1),
        date: date(2),
        slot: "snack",
        repeat: "weekdays",
    },
    { save: { pWeekdays: "plan.plan_id" } },
);
ok(
    "plan_recipe",
    {
        recipe_id: id("recipe", 3),
        date: date(3),
        slot: "dinner",
        repeat: "daily",
    },
    { save: { pDaily: "plan.plan_id" } },
);
ok(
    "plan_recipe",
    {
        recipe_id: id("recipe", 2),
        date: date(4),
        slot: "breakfast",
        repeat: "once",
        member_ids: [ALICE, BEN],
    },
    { save: { pNamed: "plan.plan_id" } },
);
// The same plan again is one plan; a repeat over the daily dinner overlaps it.
ok("plan_recipe", {
    recipe_id: id("recipe", 2),
    date: date(4),
    slot: "breakfast",
    member_ids: [ALICE, BEN],
});
no("plan_recipe", {
    recipe_id: id("recipe", 3),
    date: date(4),
    slot: "dinner",
    repeat: "weekly",
});
no("plan_recipe", {
    recipe_id: id("recipe", 1),
    date: date(-1),
    slot: "lunch",
});
// A plan for named people counts their portions: its servings are not set.
no("update_plan", { plan_id: ref("pNamed"), servings: 5 });
ok(
    "update_plan",
    { plan_id: ref("pDays"), repeat: "weekly" },
    { save: { pWeekly: "plan.plan_id" } },
);
ok(
    "update_plan",
    { plan_id: ref("pWeekly"), repeat: "days", days: [1, 5] },
    { save: { pDays2: "plan.plan_id" } },
);
// Servings for one day of a repeat.
ok("update_plan", { plan_id: ref("pDays2"), servings: 3 });
// Moved onto the seed's own Pasta pomodoro lunch: already planned there.
ok("update_plan", { plan_id: ref("pNamed"), date: date(5), slot: "lunch" });
ok(
    "update_plan",
    { plan_id: ref("pNamed"), recipe_id: id("recipe", 1) },
    { save: { pSwapped: "plan.plan_id" } },
);
no("update_plan", { plan_id: ref("pSwapped"), date: date(-2) });
no("update_plan", { plan_id: ref("pSwapped"), slot: "brunch" });
ok("get_week_plan", {});
ok("get_week_plan", {}, { as: "admin" });
ok("get_week_plan", { from: date(1) }, { as: "admin" });
ok("add_plan_missing_to_groceries", {});
ok("add_plan_missing_to_groceries", {});
// A cook logs a meal for each household member it names, whoever the agent acts for.
ok("cook_recipe", {
    recipe_id: id("recipe", 1),
    portions_by_member: [
        { user_id: ALICE, portions: 1.5 },
        { user_id: BEN, portions: 1 },
    ],
    log_meals: true,
    meal_type: "lunch",
});
ok("cook_recipe", {
    recipe_id: id("recipe", 1),
    portions_by_member: [{ user_id: ALICE, portions: 1.5 }],
});
ok("cook_recipe", {
    recipe_id: id("recipe", 2),
    portions_by_member: [{ user_id: ALICE, portions: 1 }],
    log_meals: true,
    meal_type: "lunch",
});
ok(
    "log_recipe_portion",
    { recipe_id: id("recipe", 3), portions: 1, meal_type: "breakfast" },
    { as: "admin" },
);
ok("list_expiring", { days: 7 });
ok("unplan_recipe", { plan_id: ref("pDaily"), scope: "series" });
ok("unplan_recipe", { plan_id: ref("pWeekdays"), scope: "series" });
// Every kind of change to one person's version, and an amount in lb and cups.
ok("set_recipe_variant", {
    recipe_id: id("recipe", 2),
    member_id: ALICE,
    action: "amount",
    ingredient_id: id("ingredient", 6),
    amount: 150,
    unit: "g",
});
ok("set_recipe_variant", {
    recipe_id: id("recipe", 2),
    member_id: ALICE,
    action: "food",
    ingredient_id: id("ingredient", 8),
    food_id: id("food", 10),
});
ok("set_recipe_variant", {
    recipe_id: id("recipe", 2),
    member_id: ALICE,
    action: "add",
    food_id: id("food", 5),
    amount: 50,
    unit: "g",
});
ok("set_recipe_variant", {
    recipe_id: id("recipe", 2),
    member_id: ALICE,
    action: "remove",
    ingredient_id: id("ingredient", 7),
});
ok("set_recipe_variant", {
    recipe_id: id("recipe", 3),
    member_id: BEN,
    action: "amount",
    ingredient_id: id("ingredient", 9),
    amount: 0.5,
    unit: "lb",
});
ok("set_recipe_variant", {
    recipe_id: id("recipe", 3),
    member_id: BEN,
    action: "amount",
    ingredient_id: id("ingredient", 10),
    amount: 1,
    unit: "cup",
});
ok("get_recipe", { id: id("recipe", 2), member_id: ALICE });
ok("get_recipe", { id: id("recipe", 3), member_id: BEN });
ok("get_recipe", { id: id("recipe", 3) }, { as: "admin" });
ok(
    "cook_recipe",
    {
        recipe_id: id("recipe", 3),
        portions_by_member: [{ user_id: BEN, portions: 1 }],
        deduct_stock: true,
    },
    { as: "admin" },
);
ok("add_recipe_to_grocery", {
    recipe_id: id("recipe", 3),
    store_id: id("store", 2),
    member_ids: [ALICE, BEN],
});
ok("add_recipe_to_grocery", {
    recipe_id: id("recipe", 1),
    store_id: id("store", 1),
    total_portions: 13,
});
ok("update_recipe", {
    id: id("recipe", 2),
    tags: ["Dinner", "dinner", "Quick", " quick "],
});
ok("update_recipe", { id: id("recipe", 2), notes: "   " });
ok("update_recipe_ingredient", {
    recipe_id: id("recipe", 2),
    ingredient_id: id("ingredient", 7),
    amount: 1 / 3,
    unit: "cup",
});
ok("update_recipe_ingredient", {
    recipe_id: id("recipe", 2),
    ingredient_id: id("ingredient", 8),
    amount: null,
});
ok("add_recipe_ingredient", {
    recipe_id: id("recipe", 2),
    name: "Fresh basil",
    amount: 5,
    unit: "g",
    new_food: true,
});
ok("add_recipe_ingredient", {
    recipe_id: id("recipe", 2),
    food_id: id("food", 11),
    amount: 2,
    unit: "each",
});
ok("import_recipe_from_text", {
    text: "🍝 Lemony pasta (serves 2–3)\n½ lb spaghetti\n1-2 lemons\n1 cup (240 ml) cream\n2 tbsp butter – softened\nsalt to taste\n\nBoil. Toss.",
});
ok(
    "import_recipe_from_text",
    {
        text: "Garlic toast\n2 slices bread\n1 tbsp butter\nToast it.",
        name: "Garlic toast",
        yield_portions: 2,
        ingredients: [
            { name: "Bread", amount: 2, unit: "each", food_id: id("food", 11) },
            {
                name: "Butter",
                amount: 1,
                unit: "tbsp",
                food_id: id("food", 10),
            },
        ],
    },
    { save: { toast: "recipe.id" } },
);
ok("verify_recipe", { recipe_id: ref("toast") });
ok("import_shared_recipe", {
    document: JSON.stringify({
        version: 1,
        name: "Milky tea",
        portions: 2,
        instructions: null,
        tags: [],
        ingredients: [
            {
                food_name: "Oat milk",
                amount: 200,
                unit: "ml",
                food: {
                    calories: 46,
                    protein_g: 1,
                    carbs_g: 6.7,
                    fat_g: 1.5,
                    fiber_g: 0.8,
                    sugar_g: 4,
                    saturated_fat_g: 0.2,
                    alcohol_g: null,
                    caffeine_mg: null,
                    grams_per_ml: 1.03,
                    grams_per_each: null,
                    nutrition_basis: "100ml",
                },
            },
            {
                food_name: "Tea leaves",
                amount: null,
                unit: null,
                food: {
                    calories: null,
                    protein_g: null,
                    carbs_g: null,
                    fat_g: null,
                    fiber_g: null,
                    sugar_g: null,
                    saturated_fat_g: null,
                    alcohol_g: null,
                    caffeine_mg: null,
                    grams_per_ml: null,
                    grams_per_each: null,
                },
            },
        ],
    }),
});
ok("log_recipe_portion", { recipe_id: id("recipe", 1), portions: 0.001 });
ok("log_recipe_portion", {
    recipe_id: id("recipe", 1),
    portions: 1,
    logged_at: iso(-86400),
});
ok(
    "log_recipe_portion",
    { recipe_id: id("recipe", 2), portions: 0.25 },
    { as: "admin" },
);
ok("list_recipes", {});
ok("list_expiring", { days: 3 });

// ---------- recipes: JS's number and text rules ----------
// Totals are JS left folds: portions of 0.1, 0.2 and 0.3 add up to
// 0.6000000000000001, not 0.6. Mia's portion is put back to what it was, so
// the removals below record what they did before.
ok("set_recipe_portion", {
    recipe_id: id("recipe", 1),
    member_id: id("user", 1),
    portion_count: 0.1,
});
ok("set_recipe_portion", {
    recipe_id: id("recipe", 1),
    member_id: BEN,
    portion_count: 0.2,
});
ok("set_recipe_portion", {
    recipe_id: id("recipe", 1),
    member_id: MIA,
    portion_count: 0.3,
});
ok(
    "plan_recipe",
    {
        recipe_id: id("recipe", 1),
        date: date(6),
        slot: "breakfast",
        member_ids: [id("user", 1), BEN, MIA],
    },
    { save: { pTenths: "plan.plan_id" } },
);
// Two plans on one day and slot list in the order they were planned: the
// seed's Pasta pomodoro dinner first.
ok("plan_recipe", {
    recipe_id: id("recipe", 1),
    date: date(2),
    slot: "dinner",
});
ok("get_week_plan", {});
ok("add_recipe_to_grocery", {
    recipe_id: id("recipe", 1),
    store_id: id("store", 1),
    member_ids: [id("user", 1), BEN, MIA],
});
ok("cook_recipe", {
    recipe_id: id("recipe", 1),
    portions_by_member: [
        { user_id: id("user", 1), portions: 0.1 },
        { user_id: BEN, portions: 0.2 },
        { user_id: MIA, portions: 0.3 },
    ],
    log_meals: false,
});
ok("unplan_recipe", { plan_id: ref("pTenths") });
ok("set_recipe_portion", {
    recipe_id: id("recipe", 1),
    member_id: MIA,
    portion_count: 1.5,
});
// A repeat of the same recipe in the way only on a day past the first two of
// the overlap: the Fridays of a weekday lunch that starts on a Tuesday.
ok(
    "plan_recipe",
    {
        recipe_id: id("recipe", 3),
        date: date(1),
        slot: "lunch",
        repeat: "weekdays",
    },
    { save: { pLunches: "plan.plan_id" } },
);
no("plan_recipe", {
    recipe_id: id("recipe", 3),
    date: date(1),
    slot: "lunch",
    repeat: "days",
    days: [5],
});
ok("unplan_recipe", { plan_id: ref("pLunches"), scope: "series" });
// Digits JS's \d does not read, and a space JS's \s reads (U+202F).
ok("update_recipe", {
    id: id("recipe", 2),
    instructions: "\uff11. Boil the pasta.\n\uff12. Toss with the sauce.",
});
ok("get_recipe", { id: id("recipe", 2) });
ok("import_recipe_from_text", {
    text: "Buttered milk\n10 g butter\nPour in 2\u202f% milk. Stir.",
    name: "Buttered milk",
    yield_portions: 1,
    instructions: "Pour in 2\u202f% milk. Stir.",
    ingredients: [
        { name: "Butter", amount: 10, unit: "g", food_id: id("food", 10) },
    ],
});
// The messy lines again, where they are parsed: a link with its caption.
ok("import_recipe_from_url", {
    url: "https://www.instagram.com/p/PARITY3/",
    text: "🍝 Lemony pasta (serves 2–3)\n½ lb spaghetti\n1-2 lemons\n1–2 cloves garlic\n1 cup (240 ml) cream\n2 tbsp butter – softened\nsalt to taste\n\nBoil. Toss.",
    credit: "@parity",
});
// A suggested meal at 14:00 local time is lunch: the admin in London.
ok("set_timezone", { timezone: "Europe/London" }, { as: "admin" });
ok("get_recipe", { id: id("recipe", 3) }, { as: "admin" });
ok("set_timezone", { timezone: "America/New_York" }, { as: "admin" });

// ---------- recipes: the owner's own removal, last ----------
ok("delete_recipe", { id: ref("recipe") });
no("delete_recipe", { id: id("recipe", 1) }, { as: "member" });

// ---------- a person leaves, last ----------
declined("delete_account", { confirm: false }, { as: "member" });
ok("delete_account", { confirm: true }, { as: "member" });
// The bot token has no account of its own to delete (it changes no rows).
no("delete_account", { confirm: true }, { as: "household" });
