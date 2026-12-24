-- The backfill of the product model: the numbers a plain food reads when it has none
-- of its own. It only updates rows of foods: no column, table or index changes, no
-- row is made, no nutrient value changes, and Open Food Facts' copy is never read.
--
--   1. A food whose source says `estimate` (a guess an agent saved) becomes
--      `manual`. The check constraint keeps the old value until a later contract
--      migration drops it. Every number stays where it is, so a guessed number
--      still counts as the food's own numbers: all four macros on a food that is not
--      `openfoodfacts` are custom numbers, and they stay ahead of a bought product
--      until someone picks a usual, changes them or clears them.
--   2. Each plain food (a live food, not a supply, not a product) without custom
--      numbers stores its product: the live product filed under it with all four
--      macros that was bought last (the newest `purchase` in the stock ledger), else
--      the newest made, else the lowest id. A product never bought comes after one
--      bought. This is the order `refresh_fallback` picks in, so calling it after
--      this file changes no pick and adds none. Foods that match an Open Food Facts
--      product wait for the api's sync (`refresh_off_fallbacks`): its values are read
--      in one place, the api's, not copied into SQL.
--
-- Locks: foods rows only, no other table, so while this file waits it holds nothing
-- else for a request to wait on. It first takes every row it will write, `for no
-- key update`, and every product it will point a food at, `for key share` (what the
-- foreign key would take on its own, in whatever order the update meets them), all
-- in id order, the order every request takes foods in; so a request holding foods in
-- id order waits for this file or is waited for, and the two cannot close a cycle.
-- They are held until the file's transaction ends: on 5,000 foods, the one
-- statement that finds the picks and the two updates, well under a second.
--
-- Idempotent: it writes the same pick again, so a second run changes nothing. A food
-- that holds an Open Food Facts pick and has a product to read swaps to the product,
-- as a refresh does (a pick is a product or an OFF code, never both).

do $$
declare
    picks jsonb;
    target record;
begin
    -- The pick of each plain food without custom numbers, as it is now.
    select coalesce(
        jsonb_agg(jsonb_build_object('food', f.id, 'product', pick.id)),
        '[]'::jsonb
    )
    into picks
    from public.foods f
    cross join lateral (
        select p.id
        from public.foods p
        where p.household_id = f.household_id
          and p.generic_food_id = f.id
          and p.archived_at is null
          and p.calories is not null and p.protein_g is not null
          and p.carbs_g is not null and p.fat_g is not null
        order by
            (
                select max(m.created_at)
                from public.stock_movements m
                where m.household_id = p.household_id
                  and m.food_id = p.id
                  and m.reason = 'purchase'
            ) desc nulls last,
            p.created_at desc,
            p.id
        limit 1
    ) pick
    where f.kind = 'food'
      and f.generic_food_id is null
      and not (
          f.calories is not null and f.protein_g is not null
          and f.carbs_g is not null and f.fat_g is not null
          and f.nutrition_source is distinct from 'openfoodfacts'
      )
      and f.archived_at is null;

    -- Every row either update writes or points at, taken in id order.
    for target in
        select t.id, bool_or(t.written) as written
        from (
            select (e ->> 'food')::uuid as id, true as written
            from jsonb_array_elements(picks) e
            union all
            select (e ->> 'product')::uuid, false
            from jsonb_array_elements(picks) e
            union all
            select f.id, true
            from public.foods f
            where f.nutrition_source = 'estimate'
        ) t
        group by t.id
        order by t.id
    loop
        if target.written then
            perform 1 from public.foods f where f.id = target.id for no key update;
        else
            perform 1 from public.foods f where f.id = target.id for key share;
        end if;
    end loop;

    update public.foods
    set nutrition_source = 'manual'
    where nutrition_source = 'estimate';

    -- Re-checked on the rows now held: a food or product a request changed while
    -- this waited is left for its own event to refresh.
    update public.foods f
    set fallback_product_id = pick.product,
        fallback_off_code = null,
        fallback_off = null
    from jsonb_to_recordset(picks) as pick (food uuid, product uuid)
    join public.foods p on p.id = pick.product
    where f.id = pick.food
      and p.generic_food_id = f.id
      and p.archived_at is null
      and p.calories is not null and p.protein_g is not null
      and p.carbs_g is not null and p.fat_g is not null
      and (
          f.fallback_product_id is distinct from pick.product
          or f.fallback_off_code is not null
      )
      and f.kind = 'food'
      and f.generic_food_id is null
      and f.archived_at is null
      and not (
          f.calories is not null and f.protein_g is not null
          and f.carbs_g is not null and f.fat_g is not null
          and f.nutrition_source is distinct from 'openfoodfacts'
      );
end
$$;
