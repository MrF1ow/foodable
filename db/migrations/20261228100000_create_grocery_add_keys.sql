-- One row per sheet send: the key each drawn "Add to groceries" sheet carries, so the
-- same sheet sent twice (a double tap, a retry) adds once. The row is written first in
-- the add's transaction (on conflict do nothing) and holds the answer and the picks
-- sent once the add ends; a send that fails rolls its row back, so the same sheet can
-- be sent again. Each add deletes the household's keys older than 7 days.
--
-- Expand only: a new table, no backfill, no change to an existing one.

create table if not exists public.grocery_add_keys (
    household_id uuid not null references public.households (id) on delete cascade,
    submit_key text not null,
    answer jsonb not null default '{}'::jsonb,
    created_at timestamptz not null default now(),
    primary key (household_id, submit_key)
);

alter table public.grocery_add_keys enable row level security;

grant select, insert, update, delete on public.grocery_add_keys to service_role;
revoke all on public.grocery_add_keys from anon, authenticated;

-- The sweep of old keys reads them by age.
create index if not exists grocery_add_keys_created_idx
    on public.grocery_add_keys (household_id, created_at);

-- Household-wide, like recipe_variant_overrides: members and the household bot token
-- both act with app.household_id set.
do $$
begin
    if not exists (
        select 1 from pg_policies
        where schemaname = 'public'
            and tablename = 'grocery_add_keys'
            and policyname = 'grocery_add_keys_app_household'
    ) then
        create policy grocery_add_keys_app_household
            on public.grocery_add_keys
            for all
            to foodable_app
            using (household_id = nullif(current_setting('app.household_id', true), '')::uuid)
            with check (household_id = nullif(current_setting('app.household_id', true), '')::uuid);
    end if;
end
$$;
