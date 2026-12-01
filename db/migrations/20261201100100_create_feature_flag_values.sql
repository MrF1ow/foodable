-- Feature flag values the household's owner switches live (I7, Q16, Q17).
--
-- The flags themselves (name, scope, kind, unit, fallback) are declared in
-- the api's code; a row here is only a value the owner set for one household.
-- No row means the flag's fallback, so an empty table changes nothing.
--
-- Members and the household bot token read their own household's values with
-- app.household_id set, and the owner writes them the same way; no household
-- reaches another's.
--
-- Additive and idempotent: a rollback deletes this file's ledger row and a
-- re-cutover applies it again over the table that is still there (Q25).

create table if not exists public.feature_flag_values (
    household_id uuid not null references public.households (id) on delete cascade,
    name text not null,
    value jsonb not null,
    -- Who set it last (a user id); no foreign key, so removing a person keeps the
    -- value the household runs with.
    updated_by uuid,
    updated_at timestamptz not null default now(),
    primary key (household_id, name)
);

alter table public.feature_flag_values enable row level security;

grant select, insert, update, delete on public.feature_flag_values to service_role;
grant select, insert, update, delete on public.feature_flag_values to foodable_app;
revoke all on public.feature_flag_values from anon, authenticated;

do $$
begin
    if not exists (
        select 1 from pg_policies
        where schemaname = 'public'
          and tablename = 'feature_flag_values'
          and policyname = 'feature_flag_values_app_household'
    ) then
        create policy feature_flag_values_app_household
            on public.feature_flag_values
            for all
            to foodable_app
            using (household_id = nullif(current_setting('app.household_id', true), '')::uuid)
            with check (household_id = nullif(current_setting('app.household_id', true), '')::uuid);
    end if;
end
$$;
