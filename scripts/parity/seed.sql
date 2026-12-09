-- The parity seed: one household, written entirely relative to the frozen
-- instant (public.now_utc(), see clock.sql), so day-relative values (days left,
-- expiring, plan days, weekday names) are the same on any real day.
--
-- Shared by the TS recorder and the Python api's tests: ids are fixed, so a
-- golden names the same rows in both. Run after clock.sql, as the owner, in
-- one session (the helpers below are temporary functions).
--
-- Ids are 00000000-0000-4000-8000-<kind><n>, see pg_temp.u(). The frozen
-- instant is a Monday 09:00 in America/New_York (the household's zone).

create function pg_temp.u(kind text, n integer) returns uuid language sql immutable as $$
    select ('00000000-0000-4000-8000-'
        || lpad(to_hex(array_position(array[
            'user','household','store','section','location','food','fridge','line',
            'recipe','ingredient','plan','meal','mealitem','notification','share','rule',
            'water','weight','override','rulep','client','movement','dismissal','action',
            'allergen','dislike','planrule','import'], kind)), 2, '0')
        || lpad(to_hex(n), 10, '0'))::uuid
$$;
-- A local calendar date offset from "today" in the household's zone.
create function pg_temp.d(n integer) returns date language sql stable as $$
    select ((public.now_utc() at time zone 'America/New_York')::date + n)
$$;
-- An instant offset from now.
create function pg_temp.t(secs integer) returns timestamptz language sql stable as $$
    select public.now_utc() + make_interval(secs => secs)
$$;
-- Today at a local hour, shifted by whole days.
create function pg_temp.at(days integer, hour numeric) returns timestamptz language sql stable as $$
    select (((public.now_utc() at time zone 'America/New_York')::date + days)::timestamp
            + make_interval(secs => (hour * 3600)::integer)) at time zone 'America/New_York'
$$;

-- ---------- people ----------
-- Everyone signs in with the password "parity-password".
insert into public.users (id, email, password_hash, created_at, updated_at, last_seen_at) values
    (pg_temp.u('user',1), 'owner@parity.test',  '$argon2id$v=19$m=65536,t=2,p=1$ll4odev1p5SJ8T7PdtCP7NUicc+2fz7QRSZqOWAWU04$kssQUCfFt9YMCD+puGoXucXyh8EPzdHmZ4093zMyuSg', pg_temp.at(-60, 9), pg_temp.at(-60, 9), pg_temp.t(-3600)),
    (pg_temp.u('user',2), 'admin@parity.test',  '$argon2id$v=19$m=65536,t=2,p=1$ll4odev1p5SJ8T7PdtCP7NUicc+2fz7QRSZqOWAWU04$kssQUCfFt9YMCD+puGoXucXyh8EPzdHmZ4093zMyuSg', pg_temp.at(-50, 9), pg_temp.at(-50, 9), pg_temp.t(-7200)),
    (pg_temp.u('user',3), 'member@parity.test', '$argon2id$v=19$m=65536,t=2,p=1$ll4odev1p5SJ8T7PdtCP7NUicc+2fz7QRSZqOWAWU04$kssQUCfFt9YMCD+puGoXucXyh8EPzdHmZ4093zMyuSg', pg_temp.at(-40, 9), pg_temp.at(-40, 9), pg_temp.at(-1, 9)),
    (pg_temp.u('user',4), 'nohome@parity.test', '$argon2id$v=19$m=65536,t=2,p=1$ll4odev1p5SJ8T7PdtCP7NUicc+2fz7QRSZqOWAWU04$kssQUCfFt9YMCD+puGoXucXyh8EPzdHmZ4093zMyuSg', pg_temp.at(-5, 9),  pg_temp.at(-5, 9),  null);

insert into public.profiles (user_id, timezone, preferred_weight_unit, widgets_enabled, alcohol_tracking_enabled, preferred_drink_unit, theme, hidden_nutrients, created_at, updated_at) values
    (pg_temp.u('user',1), 'America/New_York', 'lb', true,  true,  'us', 'dark',  '{}',          pg_temp.at(-60, 9), pg_temp.at(-60, 9)),
    (pg_temp.u('user',2), 'America/New_York', 'kg', true,  false, null, null,    '{caffeine}',  pg_temp.at(-50, 9), pg_temp.at(-50, 9)),
    (pg_temp.u('user',3), 'America/Chicago',  'kg', false, false, null, 'light', '{}',          pg_temp.at(-40, 9), pg_temp.at(-40, 9)),
    (pg_temp.u('user',4), 'UTC',              null, true,  false, null, null,    '{}',          pg_temp.at(-5, 9),  pg_temp.at(-5, 9));

insert into public.households (id, name, recipe_search_places, household_preferences, created_at, location, plurals_same_food) values
    (pg_temp.u('household',1), 'Parity Household', '[]'::jsonb, '{}'::jsonb, pg_temp.at(-60, 9), 'Brooklyn, NY', false);

insert into public.household_members (household_id, user_id, role, display_name, agents_can_delete) values
    (pg_temp.u('household',1), pg_temp.u('user',1), 'owner',  'Alice Owner',  true),
    (pg_temp.u('household',1), pg_temp.u('user',2), 'admin',  'Adam Admin',   false),
    (pg_temp.u('household',1), pg_temp.u('user',3), 'member', 'Mia Member',   false);
-- Adam Admin's picture, a 1x1 PNG, for /avatars/:userId. Its updated_at is a
-- fixed instant, not one relative to the frozen day: it is the `?v=` in every
-- URL of the picture, which no recording may move.
insert into public.member_avatars (household_id, user_id, content_type, bytes, updated_at) values
    (pg_temp.u('household',1), pg_temp.u('user',2), 'image/png',
     decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==', 'base64'),
     timestamptz '2026-11-01 13:00:00+00');

-- Tokens: user tokens are parity-token-<who>; the household bot token is
-- nt_hh_parity-household-token (only its sha256 is stored).
insert into public.registered_clients (id, client_name, redirect_uris, registered_at) values
    (pg_temp.u('client',1), 'Parity Agent', '{https://agent.parity.test/callback}', pg_temp.at(-30, 9));
insert into public.oauth_tokens (token, expires_at, created_at, user_id, client_id) values
    ('parity-token-owner',  pg_temp.at(300, 9), pg_temp.at(-30, 9), pg_temp.u('user',1), pg_temp.u('client',1)::text),
    ('parity-token-admin',  pg_temp.at(300, 9), pg_temp.at(-30, 9), pg_temp.u('user',2), pg_temp.u('client',1)::text),
    ('parity-token-member', pg_temp.at(300, 9), pg_temp.at(-30, 9), pg_temp.u('user',3), pg_temp.u('client',1)::text),
    ('parity-token-nohome', pg_temp.at(300, 9), pg_temp.at(-30, 9), pg_temp.u('user',4), pg_temp.u('client',1)::text);
insert into public.household_mcp_tokens (household_id, token_hash, issued_at, issued_by) values
    (pg_temp.u('household',1), decode('bebafac3bed1e747f8bd61faf0158dff9b4794f9a88643809f75c0fb48a667e4', 'hex'), pg_temp.at(-30, 9), pg_temp.u('user',1));

-- ---------- the food catalog ----------
-- Nutrition is per 100 g (per 100 ml where nutrition_basis is '100ml').
insert into public.foods (id, household_id, kind, name, normalized_name, brand, default_unit, grams_per_each, grams_per_ml,
                          calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, alcohol_g, caffeine_mg, nutrition_source,
                          allergens, created_by, nutrition_basis, created_at, updated_at) values
    (pg_temp.u('food',1), pg_temp.u('household',1), 'food', 'Eggs', 'eggs', null, 'each', 50, null, 143, 12.6, 0.7, 9.5, 0, 0.4, null, null, 'manual', '{egg}', pg_temp.u('user',1), null, pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',2), pg_temp.u('household',1), 'food', 'Milk', 'milk', null, 'ml', null, 1.03, 61, 3.2, 4.8, 3.3, 0, 5.1, null, null, 'manual', '{milk}', pg_temp.u('user',1), '100ml', pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',3), pg_temp.u('household',1), 'food', 'White rice', 'white rice', null, 'g', null, null, 130, 2.7, 28, 0.3, 0.4, 0.1, null, null, 'manual', '{}', pg_temp.u('user',1), null, pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',4), pg_temp.u('household',1), 'food', 'Chicken breast', 'chicken breast', null, 'g', null, null, 165, 31, 0, 3.6, 0, 0, null, null, 'manual', '{}', pg_temp.u('user',1), null, pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',5), pg_temp.u('household',1), 'food', 'Spinach', 'spinach', null, 'g', null, null, 23, 2.9, 3.6, 0.4, 2.2, 0.4, null, null, 'manual', '{}', pg_temp.u('user',1), null, pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',6), pg_temp.u('household',1), 'food', 'Pasta', 'pasta', null, 'g', null, null, 371, 13, 75, 1.5, 3.2, 2.7, null, null, 'manual', '{wheat}', pg_temp.u('user',1), null, pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',7), pg_temp.u('household',1), 'food', 'Canned tomatoes', 'canned tomatoes', null, 'g', null, null, 32, 1.6, 7.3, 0.3, 1.9, 4.4, null, null, 'manual', '{}', pg_temp.u('user',1), null, pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',8), pg_temp.u('household',1), 'food', 'Olive oil', 'olive oil', null, 'ml', null, 0.91, 884, 0, 0, 100, 0, 0, null, null, 'manual', '{}', pg_temp.u('user',1), null, pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',9), pg_temp.u('household',1), 'food', 'Flour', 'flour', null, 'g', null, null, 364, 10, 76, 1, 2.7, 0.3, null, null, 'manual', '{wheat}', pg_temp.u('user',1), null, pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',10), pg_temp.u('household',1), 'food', 'Butter', 'butter', null, 'g', null, null, 717, 0.9, 0.1, 81, 0, 0.1, null, null, 'manual', '{milk}', pg_temp.u('user',1), null, pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',11), pg_temp.u('household',1), 'food', 'Bread', 'bread', null, 'each', 30, null, 265, 9, 49, 3.2, 2.7, 5, null, null, 'manual', '{wheat}', pg_temp.u('user',1), null, pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',12), pg_temp.u('household',1), 'food', 'Apple', 'apple', null, 'each', 180, null, 52, 0.3, 14, 0.2, 2.4, 10, null, null, 'manual', '{}', pg_temp.u('user',1), null, pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',13), pg_temp.u('household',1), 'supply', 'Paper towels', 'paper towels', null, 'each', null, null, null, null, null, null, null, null, null, null, null, '{}', pg_temp.u('user',1), null, pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',14), pg_temp.u('household',1), 'supply', 'Dish soap', 'dish soap', null, 'each', null, null, null, null, null, null, null, null, null, null, null, '{}', pg_temp.u('user',1), null, pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',15), pg_temp.u('household',1), 'food', 'Kirkland Large Eggs', 'kirkland large eggs', 'Kirkland', 'each', 50, null, 143, 12.6, 0.7, 9.5, 0, 0.4, null, null, 'openfoodfacts', '{egg}', pg_temp.u('user',1), null, pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',16), pg_temp.u('household',1), 'food', 'Organic Valley Whole Milk', 'organic valley whole milk', 'Organic Valley', 'ml', null, 1.03, 64, 3.3, 4.7, 3.7, 0, 4.7, null, null, 'manual', '{milk}', pg_temp.u('user',1), '100ml', pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',17), pg_temp.u('household',1), 'food', 'Red wine', 'red wine', null, 'ml', null, 0.99, 85, 0.1, 2.6, 0, 0, 0.6, 9.5, null, 'manual', '{}', pg_temp.u('user',1), '100ml', pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',18), pg_temp.u('household',1), 'food', 'Coffee', 'coffee', null, 'ml', null, 1.0, 1, 0.1, 0, 0, 0, 0, null, 40, 'manual', '{}', pg_temp.u('user',1), '100ml', pg_temp.at(-30, 9), pg_temp.at(-30, 9)),
    (pg_temp.u('food',19), pg_temp.u('household',1), 'food', 'Peanut butter', 'peanut butter', null, 'g', null, null, 588, 25, 20, 50, 6, 9, null, null, 'manual', '{peanut}', pg_temp.u('user',1), null, pg_temp.at(-30, 9), pg_temp.at(-30, 9));
-- Products are foods filed under a plain food; the plain food names its usual product.
update public.foods set generic_food_id = pg_temp.u('food',1), off_source_id = '0096619000013', nutriscore_grade = 'a', nova_group = 1
    where id = pg_temp.u('food',15);
update public.foods set generic_food_id = pg_temp.u('food',2), serving_label = 'cup', serving_amount = 240, serving_unit = 'ml',
                        nutriscore_grade = 'c', nova_group = 2
    where id = pg_temp.u('food',16);
insert into public.food_barcodes (household_id, barcode, food_id) values
    (pg_temp.u('household',1), '0096619000013', pg_temp.u('food',15));
insert into public.food_aliases (household_id, alias, food_id) values
    (pg_temp.u('household',1), 'egg', pg_temp.u('food',1)),
    (pg_temp.u('household',1), 'tomato', pg_temp.u('food',7));

-- ---------- people's rules and allergens ----------
insert into public.member_allergens (id, household_id, user_id, allergen, other_label, created_at) values
    (pg_temp.u('allergen',1), pg_temp.u('household',1), pg_temp.u('user',3), 'peanut', null, pg_temp.at(-10, 9)),
    (pg_temp.u('allergen',2), pg_temp.u('household',1), pg_temp.u('user',2), 'milk',   null, pg_temp.at(-10, 9));
insert into public.member_dislikes (id, household_id, user_id, display_name, created_at, food_id) values
    (pg_temp.u('dislike',1), pg_temp.u('household',1), pg_temp.u('user',1), 'Cilantro', pg_temp.at(-10, 9), null);
insert into public.person_rules (id, household_id, user_id, body, sort_order, created_at) values
    (pg_temp.u('rulep',1), pg_temp.u('household',1), pg_temp.u('user',1), 'No dairy after 8pm', 0, pg_temp.at(-10, 9)),
    (pg_temp.u('rulep',2), pg_temp.u('household',1), pg_temp.u('user',1), 'Prefer leftovers on Thursdays', 1, pg_temp.at(-10, 9));

-- ---------- stores, sections, places ----------
insert into public.grocery_stores (id, household_id, name, sort_order, created_at) values
    (pg_temp.u('store',1), pg_temp.u('household',1), 'Costco',       0, pg_temp.at(-30, 9)),
    (pg_temp.u('store',2), pg_temp.u('household',1), 'Trader Joe''s', 1, pg_temp.at(-30, 9));
insert into public.grocery_sections (id, household_id, store_id, name, sort_order, hidden, is_other, created_at) values
    (pg_temp.u('section',1), pg_temp.u('household',1), pg_temp.u('store',1), 'Produce', 0, false, false, pg_temp.at(-30, 9)),
    (pg_temp.u('section',2), pg_temp.u('household',1), pg_temp.u('store',1), 'Dairy',   1, false, false, pg_temp.at(-30, 9)),
    (pg_temp.u('section',3), pg_temp.u('household',1), pg_temp.u('store',1), 'Other',   2, false, true,  pg_temp.at(-30, 9)),
    (pg_temp.u('section',4), pg_temp.u('household',1), pg_temp.u('store',2), 'Pantry',  0, false, false, pg_temp.at(-30, 9)),
    (pg_temp.u('section',5), pg_temp.u('household',1), pg_temp.u('store',2), 'Other',   1, false, true,  pg_temp.at(-30, 9));
-- Usuals: the plain food names its usual product, store and amount.
update public.foods set usual_product_id = pg_temp.u('food',15), usual_store_id = pg_temp.u('store',1), usual_amount = 12, usual_unit = 'each',
                        usual_added_at = pg_temp.at(-20, 9), restock_schedule = 'weekly', restock_when_low = true, restock_low_level = 3,
                        last_restocked_on = pg_temp.d(-3)
    where id = pg_temp.u('food',1);
update public.foods set usual_product_id = pg_temp.u('food',16), usual_store_id = pg_temp.u('store',2), usual_amount = 1000, usual_unit = 'ml',
                        usual_added_at = pg_temp.at(-20, 9)
    where id = pg_temp.u('food',2);

insert into public.store_rules (id, household_id, store_id, body, sort_order, created_at) values
    (pg_temp.u('rule',1), pg_temp.u('household',1), pg_temp.u('store',1), 'Buy eggs in 5 dozen packs', 0, pg_temp.at(-10, 9));
insert into public.fridge_locations (id, household_id, name, sort_order, created_at) values
    (pg_temp.u('location',1), pg_temp.u('household',1), 'Fridge',  0, pg_temp.at(-30, 9)),
    (pg_temp.u('location',2), pg_temp.u('household',1), 'Pantry',  1, pg_temp.at(-30, 9)),
    (pg_temp.u('location',3), pg_temp.u('household',1), 'Freezer', 2, pg_temp.at(-30, 9));

-- ---------- the fridge and the grocery list ----------
insert into public.fridge_items (id, household_id, location_id, kind, display_name, amount, unit, created_at, updated_at, food_id, purchased_on, opened_on, expires_on) values
    (pg_temp.u('fridge',1), pg_temp.u('household',1), pg_temp.u('location',1), 'food',   'Eggs',           12,   'each', pg_temp.at(-5, 9), pg_temp.at(-5, 9), pg_temp.u('food',1),  pg_temp.d(-5), null,         pg_temp.d(2)),
    (pg_temp.u('fridge',2), pg_temp.u('household',1), pg_temp.u('location',1), 'food',   'Milk',           1500, 'ml',   pg_temp.at(-6, 9), pg_temp.at(-6, 9), pg_temp.u('food',2),  pg_temp.d(-6), pg_temp.d(-3), pg_temp.d(1)),
    (pg_temp.u('fridge',3), pg_temp.u('household',1), pg_temp.u('location',3), 'food',   'Chicken breast', 900,  'g',    pg_temp.at(-4, 9), pg_temp.at(-4, 9), pg_temp.u('food',4),  pg_temp.d(-4), null,         pg_temp.d(4)),
    (pg_temp.u('fridge',4), pg_temp.u('household',1), pg_temp.u('location',2), 'food',   'White rice',     2000, 'g',    pg_temp.at(-20, 9),pg_temp.at(-20, 9),pg_temp.u('food',3),  pg_temp.d(-20),null,         null),
    (pg_temp.u('fridge',5), pg_temp.u('household',1), pg_temp.u('location',1), 'food',   'Spinach',        200,  'g',    pg_temp.at(-7, 9), pg_temp.at(-7, 9), pg_temp.u('food',5),  pg_temp.d(-7), pg_temp.d(-4), pg_temp.d(-1)),
    (pg_temp.u('fridge',6), pg_temp.u('household',1), pg_temp.u('location',1), 'food',   'Butter',         250,  'g',    pg_temp.at(-10, 9),pg_temp.at(-10, 9),pg_temp.u('food',10), pg_temp.d(-10),null,         pg_temp.d(20)),
    (pg_temp.u('fridge',7), pg_temp.u('household',1), pg_temp.u('location',2), 'supply', 'Paper towels',    6,   'each', pg_temp.at(-15, 9),pg_temp.at(-15, 9),pg_temp.u('food',13), pg_temp.d(-15),null,         null),
    (pg_temp.u('fridge',8), pg_temp.u('household',1), pg_temp.u('location',2), 'food',   'Pasta',          500,  'g',    pg_temp.at(-12, 9),pg_temp.at(-12, 9),pg_temp.u('food',6),  pg_temp.d(-12),null,         null);
insert into public.stock_movements (id, household_id, food_id, fridge_item_id, delta, unit, reason, grocery_line_id, recipe_id, meal_id, actor_user_id, created_at) values
    (pg_temp.u('movement',1), pg_temp.u('household',1), pg_temp.u('food',1),  pg_temp.u('fridge',1), 12,   'each', 'purchase', null, null, null, pg_temp.u('user',1), pg_temp.at(-5, 9)),
    (pg_temp.u('movement',2), pg_temp.u('household',1), pg_temp.u('food',2),  pg_temp.u('fridge',2), 1500, 'ml',   'purchase', null, null, null, pg_temp.u('user',1), pg_temp.at(-6, 9)),
    (pg_temp.u('movement',3), pg_temp.u('household',1), pg_temp.u('food',4),  pg_temp.u('fridge',3), 900,  'g',    'purchase', null, null, null, pg_temp.u('user',2), pg_temp.at(-4, 9)),
    (pg_temp.u('movement',4), pg_temp.u('household',1), pg_temp.u('food',3),  pg_temp.u('fridge',4), 2000, 'g',    'purchase', null, null, null, pg_temp.u('user',1), pg_temp.at(-20, 9)),
    (pg_temp.u('movement',5), pg_temp.u('household',1), pg_temp.u('food',5),  pg_temp.u('fridge',5), 200,  'g',    'purchase', null, null, null, pg_temp.u('user',1), pg_temp.at(-7, 9)),
    (pg_temp.u('movement',6), pg_temp.u('household',1), pg_temp.u('food',10), pg_temp.u('fridge',6), 250,  'g',    'purchase', null, null, null, pg_temp.u('user',1), pg_temp.at(-10, 9)),
    (pg_temp.u('movement',7), pg_temp.u('household',1), pg_temp.u('food',13), pg_temp.u('fridge',7), 6,    'each', 'purchase', null, null, null, pg_temp.u('user',1), pg_temp.at(-15, 9)),
    (pg_temp.u('movement',8), pg_temp.u('household',1), pg_temp.u('food',6),  pg_temp.u('fridge',8), 500,  'g',    'purchase', null, null, null, pg_temp.u('user',1), pg_temp.at(-12, 9));
insert into public.grocery_lines (id, household_id, store_id, section_id, kind, display_name, amount, unit, checked, created_at, updated_at, food_id, source, source_fridge_item_id, note) values
    (pg_temp.u('line',1), pg_temp.u('household',1), pg_temp.u('store',1), pg_temp.u('section',2), 'food',   'Milk',         1000, 'ml',   false, pg_temp.at(-2, 9),  pg_temp.at(-2, 9),  pg_temp.u('food',2),  'manual',  null, 'Whole, not skim'),
    (pg_temp.u('line',2), pg_temp.u('household',1), pg_temp.u('store',1), pg_temp.u('section',2), 'food',   'Eggs',         12,   'each', true,  pg_temp.at(-2, 9),  pg_temp.at(-1, 9),    pg_temp.u('food',1),  'restock', null, null),
    (pg_temp.u('line',3), pg_temp.u('household',1), pg_temp.u('store',2), pg_temp.u('section',4), 'food',   'Pasta',        500,  'g',    false, pg_temp.at(-1, 9),    pg_temp.at(-1, 9),    pg_temp.u('food',6),  'recipe',  null, null),
    (pg_temp.u('line',4), pg_temp.u('household',1), pg_temp.u('store',1), pg_temp.u('section',3), 'supply', 'Dish soap',    1,    'each', false, pg_temp.t(-3600*30),  pg_temp.t(-3600*30),  pg_temp.u('food',14), 'manual',  null, null),
    (pg_temp.u('line',5), pg_temp.u('household',1), pg_temp.u('store',2), pg_temp.u('section',4), 'food',   'Canned tomatoes',800,'g',    false, pg_temp.t(-3600*20),  pg_temp.t(-3600*20),  pg_temp.u('food',7),  'plan',    null, null),
    (pg_temp.u('line',6), pg_temp.u('household',1), pg_temp.u('store',1), pg_temp.u('section',1), 'food',   'Apple',        6,    'each', true,  pg_temp.t(-3600*10),  pg_temp.t(-3600*5),   pg_temp.u('food',12), 'manual',  null, null);

-- ---------- nutrition ----------
insert into public.nutrition_goals (user_id, daily_calories, daily_protein_g, daily_carbs_g, daily_fat_g, updated_at, daily_water_ml,
                                    target_weight_g, daily_fiber_g, daily_sugar_g, daily_alcohol_g, daily_caffeine_mg, goal_name, goal_note, goals_set_on) values
    (pg_temp.u('user',1), 2200, 150, 250, 70, pg_temp.at(-30, 9), 2500, 80000, 30, 50, 28, 400, 'Maintain', 'Hold steady through the winter.', pg_temp.d(-30)),
    (pg_temp.u('user',3), 1800, 90, 200, 60, pg_temp.at(-20, 9), 2000, null,  25, 40, null, null, null, null, pg_temp.d(-20));
insert into public.nutrition_goal_days (id, household_id, user_id, date, daily_calories, daily_protein_g, created_at, updated_at) values
    (pg_temp.u('plan',900), pg_temp.u('household',1), pg_temp.u('user',1), pg_temp.d(-1), 2600, 170, pg_temp.at(-2, 9), pg_temp.at(-2, 9));

insert into public.meals (id, logged_at, meal_type, description, calories, protein_g, carbs_g, fat_g, notes, user_id, idempotency_key, fiber_g, sugar_g, alcohol_g, caffeine_mg, servings) values
    (pg_temp.u('meal',1), pg_temp.at(0, 8),    'breakfast', 'Scrambled eggs and toast', 420, 28,  30,  22,  'Two slices', pg_temp.u('user',1), null, 2,   3,   0,    0,    1),
    (pg_temp.u('meal',2), pg_temp.at(-1, 12.5),'lunch',     'Chicken and rice bowl',    650, 52,  70,  12,  null,         pg_temp.u('user',1), null, 4,   3,   0,    0,    1),
    (pg_temp.u('meal',3), pg_temp.at(-1, 19),  'dinner',    'Pasta pomodoro',           720, 22,  120, 14,  null,         pg_temp.u('user',1), null, 7,   10,  0,    0,    1),
    (pg_temp.u('meal',4), pg_temp.at(-1, 20.5),'snack',     'Glass of red wine',        125, 0.2, 3.8, 0,   null,         pg_temp.u('user',1), null, 0,   0.9, 14,   0,    1),
    (pg_temp.u('meal',5), pg_temp.at(-2, 8.25),'breakfast', 'Black coffee',             5,   0.3, 0,   0,   null,         pg_temp.u('user',1), null, 0,   0,   0,    95,   1),
    (pg_temp.u('meal',6), pg_temp.at(-2, 13),  'lunch',     'Apple and peanut butter',  300, 8,   32,  17,  null,         pg_temp.u('user',1), null, 6,   22,  0,    0,    1),
    (pg_temp.u('meal',7), pg_temp.at(-3, 19.5),'dinner',    'Takeout curry',            900, 35,  90,  45,  'Restaurant', pg_temp.u('user',1), null, 8,   14,  0,    0,    1),
    (pg_temp.u('meal',8), pg_temp.at(0, 7.5),  'breakfast', 'Oatmeal with berries',     350, 12,  58,  8,   null,         pg_temp.u('user',3), null, 8,   12,  null, null, 1),
    (pg_temp.u('meal',9), pg_temp.at(-1, 18.5),'dinner',    'Chicken and rice bowl',    620, 48,  68,  11,  null,         pg_temp.u('user',3), null, 3,   2,   null, null, 1);
insert into public.meal_items (id, meal_id, user_id, household_id, food_id, recipe_id, label, amount, unit, grams, portions, calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, alcohol_g, caffeine_mg, sort_order, created_at) values
    (pg_temp.u('mealitem',1), pg_temp.u('meal',1), pg_temp.u('user',1), pg_temp.u('household',1), pg_temp.u('food',1),  null, 'Eggs',  3, 'each', 150, null, 215, 18.9, 1.1, 14.3, 0,   0.6, null, null, 0, pg_temp.at(0, 8)),
    (pg_temp.u('mealitem',2), pg_temp.u('meal',1), pg_temp.u('user',1), pg_temp.u('household',1), pg_temp.u('food',11), null, 'Bread', 2, 'each', 60,  null, 159, 5.4,  29.4,1.9,  1.6, 3,   null, null, 1, pg_temp.at(0, 8));
insert into public.water_log (id, user_id, amount_ml, logged_at, notes, created_at, idempotency_key) values
    (pg_temp.u('water',1), pg_temp.u('user',1), 500,  pg_temp.at(0, 8.5),  null,        pg_temp.at(0, 8.5),  null),
    (pg_temp.u('water',2), pg_temp.u('user',1), 1000, pg_temp.at(-1, 13),  'With lunch', pg_temp.at(-1, 13), null),
    (pg_temp.u('water',3), pg_temp.u('user',1), 750,  pg_temp.at(-1, 18),  null,        pg_temp.at(-1, 18),  null),
    (pg_temp.u('water',4), pg_temp.u('user',3), 600,  pg_temp.at(0, 9),    null,        pg_temp.at(0, 9),    null);
insert into public.weight_log (id, user_id, weight_g, logged_at, notes, created_at, idempotency_key) values
    (pg_temp.u('weight',1), pg_temp.u('user',1), 84000, pg_temp.at(-14, 7), null,       pg_temp.at(-14, 7), null),
    (pg_temp.u('weight',2), pg_temp.u('user',1), 83400, pg_temp.at(-7, 7),  null,       pg_temp.at(-7, 7),  null),
    (pg_temp.u('weight',3), pg_temp.u('user',1), 83000, pg_temp.at(-1, 7),  'After run', pg_temp.at(-1, 7), null),
    (pg_temp.u('weight',4), pg_temp.u('user',3), 61000, pg_temp.at(-3, 7),  null,       pg_temp.at(-3, 7),  null);

-- ---------- recipes ----------
insert into public.recipes (id, household_id, creator_id, name, yield_portions, created_at, updated_at, instructions, source_url, tags, notes,
                            prep_minutes, cook_minutes, verification, draft_expires_at) values
    (pg_temp.u('recipe',1), pg_temp.u('household',1), pg_temp.u('user',1), 'Chicken fried rice', 4, pg_temp.at(-25, 9), pg_temp.at(-25, 9),
        E'1. Cook the rice and let it cool.\n2. Fry the chicken in olive oil until golden.\n3. Scramble the eggs into the pan, add spinach and rice, and toss until hot.',
        null, '{dinner,quick}', 'Day-old rice works best.', 10, 15, 'verified', null),
    (pg_temp.u('recipe',2), pg_temp.u('household',1), pg_temp.u('user',2), 'Pasta pomodoro', 2, pg_temp.at(-20, 9), pg_temp.at(-20, 9),
        E'1. Boil the pasta.\n2. Simmer the tomatoes with olive oil, then toss with the pasta.',
        'https://recipes.parity.test/pomodoro', '{dinner,vegetarian}', null, 5, 20, 'verified', null),
    (pg_temp.u('recipe',3), pg_temp.u('household',1), pg_temp.u('user',1), 'Pancakes', 4, pg_temp.at(-15, 9), pg_temp.at(-15, 9),
        E'1. Whisk flour, milk and eggs.\n2. Fry in butter until golden on both sides.',
        null, '{breakfast}', null, 10, 10, 'verified', null),
    (pg_temp.u('recipe',4), pg_temp.u('household',1), pg_temp.u('user',1), 'Garlic noodles', 2, pg_temp.at(-2, 9), pg_temp.at(-2, 9),
        E'1. Boil the noodles.\n2. Toss with garlic butter.',
        'https://recipes.parity.test/garlic-noodles', '{}', null, null, null, 'unverified', pg_temp.at(5, 9));
insert into public.recipe_ingredients (id, household_id, recipe_id, kind, display_name, amount, unit, sort_order, created_at, food_id, note) values
    (pg_temp.u('ingredient',1),  pg_temp.u('household',1), pg_temp.u('recipe',1), 'food', 'White rice',     300,  'g',    0, pg_temp.at(-25, 9), pg_temp.u('food',3),  'cooked and cooled'),
    (pg_temp.u('ingredient',2),  pg_temp.u('household',1), pg_temp.u('recipe',1), 'food', 'Chicken breast', 400,  'g',    1, pg_temp.at(-25, 9), pg_temp.u('food',4),  'diced'),
    (pg_temp.u('ingredient',3),  pg_temp.u('household',1), pg_temp.u('recipe',1), 'food', 'Eggs',            3,    'each', 2, pg_temp.at(-25, 9), pg_temp.u('food',1),  null),
    (pg_temp.u('ingredient',4),  pg_temp.u('household',1), pg_temp.u('recipe',1), 'food', 'Spinach',         100,  'g',    3, pg_temp.at(-25, 9), pg_temp.u('food',5),  null),
    (pg_temp.u('ingredient',5),  pg_temp.u('household',1), pg_temp.u('recipe',1), 'food', 'Olive oil',       15,   'ml',   4, pg_temp.at(-25, 9), pg_temp.u('food',8),  null),
    (pg_temp.u('ingredient',6),  pg_temp.u('household',1), pg_temp.u('recipe',2), 'food', 'Pasta',          200,  'g',    0, pg_temp.at(-20, 9), pg_temp.u('food',6),  null),
    (pg_temp.u('ingredient',7),  pg_temp.u('household',1), pg_temp.u('recipe',2), 'food', 'Canned tomatoes',400,  'g',    1, pg_temp.at(-20, 9), pg_temp.u('food',7),  null),
    (pg_temp.u('ingredient',8),  pg_temp.u('household',1), pg_temp.u('recipe',2), 'food', 'Olive oil',       20,   'ml',   2, pg_temp.at(-20, 9), pg_temp.u('food',8),  null),
    (pg_temp.u('ingredient',9),  pg_temp.u('household',1), pg_temp.u('recipe',3), 'food', 'Flour',          200,  'g',    0, pg_temp.at(-15, 9), pg_temp.u('food',9),  null),
    (pg_temp.u('ingredient',10), pg_temp.u('household',1), pg_temp.u('recipe',3), 'food', 'Milk',           300,  'ml',   1, pg_temp.at(-15, 9), pg_temp.u('food',2),  null),
    (pg_temp.u('ingredient',11), pg_temp.u('household',1), pg_temp.u('recipe',3), 'food', 'Eggs',            2,    'each', 2, pg_temp.at(-15, 9), pg_temp.u('food',1),  null),
    (pg_temp.u('ingredient',12), pg_temp.u('household',1), pg_temp.u('recipe',3), 'food', 'Butter',          30,   'g',    3, pg_temp.at(-15, 9), pg_temp.u('food',10), null),
    (pg_temp.u('ingredient',13), pg_temp.u('household',1), pg_temp.u('recipe',4), 'food', 'Pasta',          200,  'g',    0, pg_temp.at(-2, 9),  pg_temp.u('food',6),  null);
insert into public.recipe_imports (recipe_id, household_id, source_kind, source_url, source_text, source_text_origin, transcript, credit, unresolved_lines, problems, imported_at, dismissed_mentions) values
    (pg_temp.u('recipe',4), pg_temp.u('household',1), 'website', 'https://recipes.parity.test/garlic-noodles', null, null, null, 'Parity Kitchen',
     '["4 cloves garlic, minced"]'::jsonb, '[]'::jsonb, pg_temp.at(-2, 9), '[]'::jsonb);
insert into public.recipe_portions (recipe_id, household_id, user_id, portion_count) values
    (pg_temp.u('recipe',1), pg_temp.u('household',1), pg_temp.u('user',1), 1.5),
    (pg_temp.u('recipe',1), pg_temp.u('household',1), pg_temp.u('user',3), 1);
insert into public.recipe_variant_overrides (id, household_id, recipe_id, user_id, ingredient_id, action, amount, unit, food_id, display_name, created_at, updated_at) values
    (pg_temp.u('override',1), pg_temp.u('household',1), pg_temp.u('recipe',1), pg_temp.u('user',3), pg_temp.u('ingredient',4), 'remove', null, null, null, null, pg_temp.at(-3, 9), pg_temp.at(-3, 9)),
    (pg_temp.u('override',2), pg_temp.u('household',1), pg_temp.u('recipe',1), pg_temp.u('user',3), pg_temp.u('ingredient',1), 'amount', 200, 'g', null, null, pg_temp.at(-3, 9), pg_temp.at(-3, 9));
insert into public.recipe_favourites (household_id, user_id, recipe_id, created_at) values
    (pg_temp.u('household',1), pg_temp.u('user',1), pg_temp.u('recipe',1), pg_temp.at(-10, 9));
insert into public.recipe_plans (id, household_id, recipe_id, date, slot, servings, created_by, created_at, member_ids) values
    (pg_temp.u('plan',1), pg_temp.u('household',1), pg_temp.u('recipe',3), pg_temp.d(0), 'breakfast', 4, pg_temp.u('user',1), pg_temp.at(-3, 9), array[pg_temp.u('user',1), pg_temp.u('user',3)]),
    (pg_temp.u('plan',2), pg_temp.u('household',1), pg_temp.u('recipe',1), pg_temp.d(1), 'dinner',    4, pg_temp.u('user',1), pg_temp.at(-3, 9), array[pg_temp.u('user',1), pg_temp.u('user',3)]),
    (pg_temp.u('plan',3), pg_temp.u('household',1), pg_temp.u('recipe',2), pg_temp.d(2), 'dinner',    2, pg_temp.u('user',2), pg_temp.at(-2, 9), array[pg_temp.u('user',2)]),
    (pg_temp.u('plan',4), pg_temp.u('household',1), pg_temp.u('recipe',2), pg_temp.d(5), 'lunch',     2, pg_temp.u('user',2), pg_temp.at(-2, 9), '{}');
insert into public.plan_rules (id, household_id, recipe_id, meal, servings, starts_on, rule, days, ends_on, skipped_on, created_by, created_at, updated_at, member_ids) values
    (pg_temp.u('planrule',1), pg_temp.u('household',1), pg_temp.u('recipe',3), 'breakfast', 4, pg_temp.d(7), 'weekly', '{}', null, '{}', pg_temp.u('user',1), pg_temp.at(-3, 9), pg_temp.at(-3, 9), '{}');

-- ---------- notifications, dismissals, shares ----------
-- Event rows only: a condition row is re-derived from the data when the inbox is read.
insert into public.notifications (id, household_id, recipient_user_id, kind, bucket, source, notice_key, subject_kind, subject_id, actor_user_id, payload, created_at, read_at, snoozed_until, snoozed_by, dismissed_at, dismissed_by, resolved_at) values
    (pg_temp.u('notification',1), pg_temp.u('household',1), pg_temp.u('user',1), 'recipe_changes',   'household', 'event', 'event:00000000-0000-4000-8000-0e0000000001', 'recipe', pg_temp.u('recipe',2), pg_temp.u('user',2), '{"recipeName":"Pasta pomodoro","code":"recipe.removed"}'::jsonb, pg_temp.at(-2, 9),  null, null, null, null, null, null),
    (pg_temp.u('notification',2), pg_temp.u('household',1), pg_temp.u('user',1), 'week_plan_changes','household', 'event', 'event:00000000-0000-4000-8000-0e0000000002', 'recipe', pg_temp.u('recipe',1), pg_temp.u('user',3), '{"recipeName":"Chicken fried rice","change":"moved","date":"2026-12-02","slot":"dinner"}'::jsonb, pg_temp.at(-1, 9),  pg_temp.t(-3600*6), null, null, null, null, null),
    (pg_temp.u('notification',3), pg_temp.u('household',1), pg_temp.u('user',1), 'new_usuals',      'household', 'event', 'event:00000000-0000-4000-8000-0e0000000003', 'food',   pg_temp.u('food',2),   pg_temp.u('user',2), '{"foodName":"Milk"}'::jsonb, pg_temp.t(-3600*20), null, null, null, null, null, null),
    (pg_temp.u('notification',4), pg_temp.u('household',1), pg_temp.u('user',1), 'new_usuals',      'household', 'event', 'event:00000000-0000-4000-8000-0e0000000004', 'food',   pg_temp.u('food',1),   pg_temp.u('user',2), '{"foodName":"Eggs"}'::jsonb, pg_temp.t(-3600*20), null, pg_temp.at(2, 9), pg_temp.u('user',1), null, null, null),
    (pg_temp.u('notification',5), pg_temp.u('household',1), pg_temp.u('user',1), 'recipe_changes',   'household', 'event', 'event:00000000-0000-4000-8000-0e0000000005', 'recipe', pg_temp.u('recipe',3), pg_temp.u('user',3), '{"recipeName":"Pancakes","code":"recipe.removed"}'::jsonb, pg_temp.t(-3600*5), null, null, null, null, null, null),
    (pg_temp.u('notification',6), pg_temp.u('household',1), pg_temp.u('user',3), 'recipe_changes',   'household', 'event', 'event:00000000-0000-4000-8000-0e0000000001', 'recipe', pg_temp.u('recipe',2), pg_temp.u('user',2), '{"recipeName":"Pasta pomodoro","code":"recipe.removed"}'::jsonb, pg_temp.at(-2, 9),  null, null, null, null, null, null);
insert into public.notification_prefs (household_id, user_id, kind, enabled, updated_at) values
    (pg_temp.u('household',1), pg_temp.u('user',1), 'weigh_in_due', false, pg_temp.at(-9, 9));
-- Public share links: /s/parityRecipeShareToken000000000000000000000 (a recipe),
-- /s/parityListShareToken00000000000000000000000 (the list, revoked).
insert into public.share_links (id, household_id, kind, target_id, token_hash, created_by, created_at, expires_at, revoked_at) values
    (pg_temp.u('share',1), pg_temp.u('household',1), 'recipe', pg_temp.u('recipe',1), '6b3b0aebf45dbf44a44750a6bdfa58938f0193b4c444de12e523fce3f1ed0bed', pg_temp.u('user',1), pg_temp.at(-3, 9), pg_temp.at(27, 9), null),
    (pg_temp.u('share',2), pg_temp.u('household',1), 'grocery_list', null, 'aa2300cd32c39b952899af7a699717bacfae0e6f259346512dbd0f66be0987b2', pg_temp.u('user',1), pg_temp.at(-8, 9), pg_temp.at(22, 9), pg_temp.at(-2, 9));
insert into public.food_cache (source, source_id, payload, fetched_at) values
    ('openfoodfacts', '0096619000013', '{"code":"0096619000013","product_name":"Large Eggs","brands":"Kirkland Signature"}'::jsonb, pg_temp.at(-20, 9));
