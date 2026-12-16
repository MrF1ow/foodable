-- Open Food Facts copy: unmodified product documents for one region, the
-- single sync state row, and the codes a full import has seen. Global, like
-- food_cache: no household_id. RLS is on with no policy, so only the owner
-- (and service_role, which bypasses RLS) can read or write them.
create extension if not exists pg_trgm with schema public;

create table public.off_products (
    code text primary key,
    product jsonb not null,
    last_modified_t bigint not null,
    search_text text generated always as (
        lower(
            coalesce(
                nullif(product->>'product_name', ''),
                product->>'product_name_en',
                ''
            )
            || ' ' || coalesce(product->>'brands', '')
        )
    ) stored
);

create index off_products_search_text_trgm_idx
    on public.off_products using gin (search_text public.gin_trgm_ops);

create table public.off_sync_state (
    id smallint primary key default 1 check (id = 1),
    region text,
    ready boolean not null default false,
    delta_cursor bigint,
    last_full_at timestamptz,
    last_checked_at timestamptz,
    row_count bigint,
    last_run_at timestamptz,
    last_error text,
    retry_at timestamptz
);

create table public.off_import_seen (
    code text primary key
);

alter table public.off_import_seen set unlogged;

alter table public.off_products enable row level security;
alter table public.off_sync_state enable row level security;
alter table public.off_import_seen enable row level security;

grant select, insert, update, delete on table public.off_products to service_role;
grant select, insert, update, delete on table public.off_sync_state to service_role;
grant select, insert, update, delete on table public.off_import_seen to service_role;

-- The first sync inserts the single row. A migrated database stays empty until then.
