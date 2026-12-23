-- The Open Food Facts copy keeps what a later step needs to say what a product
-- is: a concept on each product (the one thing its ingredients name, such as
-- en:rolled-oats), OFF's ingredients taxonomy in a global table of its own, and
-- the version of what the copy keeps, so a change to it can force one full import.
-- Nothing reads them yet. Additive only: no column or table is dropped or changed.
--
-- off_concepts is global, like off_products: no household_id. The sync writes it
-- as the owner (service_role bypasses row level security). A person's request
-- reads the taxonomy and the copy, so both get a select-only policy for
-- foodable_app and no policy for writes, which row level security then refuses.
--
-- Idempotent: a rollback deletes this file's ledger row and a re-cutover applies
-- it again over the columns and the table that are still there.

-- First, because a lookup reads off_sync_state and then off_products: locking them in
-- the other order would deadlock with a lookup that is under way.
alter table public.off_sync_state
    add column if not exists kept_version integer not null default 0;

alter table public.off_products add column if not exists concept text;

-- Most products have no concept, so the index holds only the ones that do.
create index if not exists off_products_concept_idx
    on public.off_products (concept)
    where concept is not null;

create table if not exists public.off_concepts (
    -- The taxonomy's own id, such as en:rolled-oats.
    id text primary key,
    name_en text,
    -- The English name folded the way food names are, or the id's slug when the
    -- entry has no English name.
    folded text not null,
    -- The id without its language prefix, hyphens as spaces, folded the same way.
    folded_slug text not null,
    parents text[] not null default '{}'
);

create index if not exists off_concepts_folded_idx
    on public.off_concepts (folded);
create index if not exists off_concepts_folded_slug_idx
    on public.off_concepts (folded_slug);

alter table public.off_concepts enable row level security;

grant select, insert, update, delete on table public.off_concepts to service_role;
grant select on table public.off_concepts to foodable_app;

do $$
begin
    if not exists (
        select 1 from pg_policies
        where schemaname = 'public'
          and tablename = 'off_concepts'
          and policyname = 'off_concepts_app_select'
    ) then
        create policy off_concepts_app_select
            on public.off_concepts
            for select
            to foodable_app
            using (true);
    end if;

    if not exists (
        select 1 from pg_policies
        where schemaname = 'public'
          and tablename = 'off_products'
          and policyname = 'off_products_app_select'
    ) then
        create policy off_products_app_select
            on public.off_products
            for select
            to foodable_app
            using (true);
    end if;
end
$$;
