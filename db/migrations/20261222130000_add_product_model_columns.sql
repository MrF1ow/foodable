-- The columns the product model puts on foods: a food's fallback (a product filed
-- under it, or an Open Food Facts product whose numbers it keeps), the concept it was
-- matched to, and whether an agent or a quick log made it. Nothing stores a fallback
-- yet, so every row reads as it did. Additive only: no column is dropped or changed,
-- no existing index changes, and nothing is backfilled.
--
-- Every new column is nullable or has a constant default, so Postgres adds it without
-- rewriting the table, and the api that is running while this applies (which names
-- none of them) keeps reading and writing foods as before. The only statements that
-- scan the table are the foreign key and the three checks, which cover every food of
-- every household in one table of a few thousand rows.
--
-- This file locks foods and no other table, so while it waits for foods it holds no
-- other one. A file that held a second table could close a cycle with a request that
-- took the two in the other order, so the marks the same model puts on other tables
-- are one file each.
--
-- Idempotent: a rollback deletes this file's ledger row and a re-cutover applies it
-- again over the columns that are still there.

alter table public.foods
    -- The one thing the food's name or a person says it is (an OFF taxonomy id such
    -- as en:egg), and which of the two said it.
    add column if not exists concept text,
    add column if not exists concept_source text,
    -- The fallback of a plain food with no usual product and no numbers typed on it:
    -- a product filed under it (set null when that product row goes), or an OFF
    -- product by its code with its kept fields as the copy held them, so the food
    -- keeps its numbers when the row leaves the copy. Never both.
    add column if not exists fallback_product_id uuid references public.foods (id) on delete set null,
    add column if not exists fallback_off_code text,
    add column if not exists fallback_off jsonb,
    -- Made while an agent was calling a tool, and made by a quick log.
    add column if not exists ai_made boolean not null default false,
    add column if not exists quick_logged boolean not null default false;

do $$
begin
    if not exists (
        select 1 from pg_constraint
        where conrelid = 'public.foods'::regclass
          and conname = 'foods_concept_source_check'
    ) then
        alter table public.foods
            add constraint foods_concept_source_check
            check (concept_source in ('name', 'person'));
    end if;

    if not exists (
        select 1 from pg_constraint
        where conrelid = 'public.foods'::regclass
          and conname = 'foods_fallback_one_source'
    ) then
        alter table public.foods
            add constraint foods_fallback_one_source
            check (fallback_product_id is null or fallback_off_code is null);
    end if;

    if not exists (
        select 1 from pg_constraint
        where conrelid = 'public.foods'::regclass
          and conname = 'foods_fallback_off_pair'
    ) then
        alter table public.foods
            add constraint foods_fallback_off_pair
            check ((fallback_off_code is null) = (fallback_off is null));
    end if;
end
$$;

-- Each holds only the foods that have the column set (most have none), so the
-- build is small and a write that sets none of them keeps no index entry.
create index if not exists foods_fallback_product_idx
    on public.foods (household_id, fallback_product_id)
    where fallback_product_id is not null;

create index if not exists foods_fallback_off_code_idx
    on public.foods (household_id, fallback_off_code)
    where fallback_off_code is not null;

create index if not exists foods_concept_idx
    on public.foods (household_id, concept)
    where concept is not null;
