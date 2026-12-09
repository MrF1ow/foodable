-- Two hand-overs at once could deadlock instead of refusing the second.
--
-- The function locked the household's member rows with no order, so concurrent
-- transfers could take the same rows in different orders and Postgres aborted
-- one with "deadlock detected". Now the rows are locked in user_id order; checks,
-- roles and grants are unchanged. Only the function body is replaced: no rows
-- touched, nothing dropped.

create or replace function public.transfer_household_ownership(
    p_household_id uuid,
    p_from_user_id uuid,
    p_to_user_id uuid
)
returns void
language plpgsql
security definer
set search_path = ''
as $$
begin
    if p_household_id is null or p_from_user_id is null or p_to_user_id is null then
        raise exception 'household, current owner and new owner are required';
    end if;

    if p_from_user_id = p_to_user_id then
        raise exception 'that person is already the owner';
    end if;

    -- Serialize against a concurrent transfer or removal in this household. The
    -- rows are locked in user_id order, so two transfers queue instead of deadlocking.
    perform 1
    from public.household_members m
    where m.household_id = p_household_id
    order by m.user_id
    for update;

    if not exists (
        select 1
        from public.household_members m
        where m.household_id = p_household_id
          and m.user_id = p_from_user_id
          and m.role = 'owner'
    ) then
        raise exception 'only the household owner may transfer ownership';
    end if;

    if not exists (
        select 1
        from public.household_members m
        where m.household_id = p_household_id
          and m.user_id = p_to_user_id
    ) then
        raise exception 'not a household member';
    end if;

    update public.household_members
    set role = 'admin'
    where household_id = p_household_id
      and user_id = p_from_user_id;

    update public.household_members
    set role = 'owner'
    where household_id = p_household_id
      and user_id = p_to_user_id;
end;
$$;

revoke all on function public.transfer_household_ownership(uuid, uuid, uuid) from public;
revoke execute on function public.transfer_household_ownership(uuid, uuid, uuid) from anon, authenticated;
grant execute on function public.transfer_household_ownership(uuid, uuid, uuid) to service_role;
