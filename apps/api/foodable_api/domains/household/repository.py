"""SQL for the household's own tables: ``households``, ``household_members``,
``household_invites``, ``household_mcp_tokens``, ``member_avatars``, and a person's
logins and tokens (``users``, ``oauth_tokens``, ``refresh_tokens``, ``auth_codes``).

Each function runs in the transaction it is handed, as whoever opened it: the
service picks the caller's actor where the Bun adapters ran as the caller, and the
system where they ran as the system (``db/household.ts``, ``db/invites.ts``,
``db/avatars.ts``, ``db/tokens.ts``, ``db/users.ts``). Error wording is the Bun
adapters' (``Failed to <context>: <message>``).
"""

from typing import Any

from foodable_api.core.db import Tx, failing_as

# The keys of household_preferences that are not part of the typed config: an update
# keeps them as they are (db/household.ts updateHouseholdConfig).
GROCERY_DEFAULT_STORE_KEY = "grocery.default_store_id"
GROCERY_USE_USUAL_STORE_KEY = "grocery.use_usual_store"
SCORE_DEFAULT_KEY = "score.default"
AGENTS_DESTRUCTIVE_ALLOWED_KEY = "agents.destructive_allowed"


# ---- members


async def membership(
    tx: Tx, user_id: str, household_id: str | None = None
) -> dict[str, Any] | None:
    query = (
        "select household_id, user_id, role, display_name "
        "from public.household_members where user_id = %s"
    )
    params: tuple[str, ...] = (user_id,)
    if household_id is not None:
        query += " and household_id = %s"
        params = (user_id, household_id)
    with failing_as("load household membership"):
        return await tx.maybe_one(query, params, "load household membership")


async def list_members(tx: Tx, household_id: str) -> list[dict[str, Any]]:
    with failing_as("list household members"):
        return await tx.rows(
            "select household_id, user_id, role, display_name from public.household_members "
            "where household_id = %s order by display_name asc",
            (household_id,),
        )


async def members_last_seen(tx: Tx, household_id: str) -> dict[str, str | None]:
    """When each member was last active (``listMembersLastSeen``); run as the
    system, since a ``users`` row is visible only to its own person."""
    found = await tx.rows(
        "select u.id, u.last_seen_at from public.users u "
        "join public.household_members m on m.user_id = u.id "
        "where m.household_id = %s",
        (household_id,),
    )
    return {str(r["id"]): r["last_seen_at"] for r in found}


async def add_member(
    tx: Tx, household_id: str, user_id: str, display_name: str
) -> str | None:
    found = await tx.maybe_one(
        "select public.add_household_member(p_household_id => %s::uuid, "
        "p_auth_user_id => %s::uuid, p_display_name => %s) as id",
        (household_id, user_id, display_name),
        "add household member",
    )
    value = found.get("id") if found else None
    return str(value) if isinstance(value, str) and value else None


async def set_member_role(tx: Tx, household_id: str, user_id: str, role: str) -> bool:
    """Admin or member; never the owner's row (ownership moves only through
    ``transfer_ownership``). False when no row was changed."""
    changed = await tx.rows(
        "update public.household_members set role = %s "
        "where household_id = %s and user_id = %s and role <> 'owner' "
        "returning user_id",
        (role, household_id, user_id),
    )
    return bool(changed)


async def transfer_ownership(
    tx: Tx, household_id: str, from_user_id: str, to_user_id: str
) -> None:
    with failing_as("transfer ownership"):
        await tx.execute(
            "select public.transfer_household_ownership(p_household_id => %s::uuid, "
            "p_from_user_id => %s::uuid, p_to_user_id => %s::uuid)",
            (household_id, from_user_id, to_user_id),
        )


async def update_display_name(
    tx: Tx, household_id: str, user_id: str, display_name: str
) -> None:
    with failing_as("update display name"):
        await tx.execute(
            "update public.household_members set display_name = %s "
            "where household_id = %s and user_id = %s",
            (display_name, household_id, user_id),
        )


async def member_agents_can_delete(tx: Tx, household_id: str, user_id: str) -> bool:
    with failing_as("load member agents switch"):
        found = await tx.maybe_one(
            "select agents_can_delete as allowed from public.household_members "
            "where household_id = %s and user_id = %s",
            (household_id, user_id),
            "load member agents switch",
        )
    return bool(found) and found.get("allowed") is True


async def set_member_agents_can_delete(
    tx: Tx, household_id: str, user_id: str, allowed: bool
) -> bool | None:
    with failing_as("save agents switch"):
        found = await tx.maybe_one(
            "update public.household_members set agents_can_delete = %s::boolean "
            "where household_id = %s and user_id = %s "
            "returning agents_can_delete as allowed",
            (allowed, household_id, user_id),
            "save member agents switch",
        )
    return None if found is None else found.get("allowed") is True


async def lock_member(tx: Tx, household_id: str, user_id: str) -> str | None:
    """The member's role, with their row locked until the commit; None when they are
    not a member of ``household_id``."""
    found = await tx.maybe_one(
        "select role from public.household_members "
        "where household_id = %s and user_id = %s for update",
        (household_id, user_id),
        "load household member",
    )
    return None if found is None else str(found["role"])


# ---- households


async def any_household(tx: Tx) -> bool:
    with failing_as("load household"):
        found = await tx.rows("select id from public.households limit 1")
    return bool(found)


async def create_household(
    tx: Tx, user_id: str, name: str, display_name: str, allow_additional: bool
) -> str | None:
    found = await tx.maybe_one(
        "select public.create_household(p_user_id => %s::uuid, p_name => %s, "
        "p_display_name => %s, p_allow_additional => %s) as id",
        (user_id, name, display_name, allow_additional),
        "create household",
    )
    value = found.get("id") if found else None
    return str(value) if isinstance(value, str) and value else None


async def config_row(tx: Tx, household_id: str) -> dict[str, Any] | None:
    with failing_as("load household config"):
        return await tx.maybe_one(
            "select name, recipe_search_places, household_preferences "
            "from public.households where id = %s",
            (household_id,),
            "load household config",
        )


async def owner_timezone(tx: Tx, household_id: str) -> str | None:
    """The stored zone of the household's owner (``None`` when they set none)."""
    with failing_as("load owner timezone"):
        found = await tx.maybe_one(
            "select p.timezone from public.household_members hm "
            "join public.profiles p on p.user_id = hm.user_id "
            "where hm.household_id = %s and hm.role = 'owner' "
            "order by hm.user_id limit 1",
            (household_id,),
            "load owner timezone",
        )
    value = found.get("timezone") if found else None
    return None if value is None else str(value)


async def lock_household(tx: Tx, household_id: str) -> None:
    """``for no key update``: saves of the config wait for each other without
    blocking inserts into the tables that reference the household."""
    await tx.execute(
        "select 1 from public.households where id = %s for no key update",
        (household_id,),
    )


async def update_config(
    tx: Tx, household_id: str, name: str, places_json: str, prefs_json: str
) -> dict[str, Any] | None:
    """Writes the typed config; the restock run's own keys and the grocery, score
    and agents keys stay as they are stored."""
    with failing_as("update household config"):
        return await tx.maybe_one(
            "update public.households set "
            "name = %s, "
            "recipe_search_places = %s::jsonb, "
            "household_preferences = jsonb_set("
            "  jsonb_set(%s::jsonb, '{restock,lastRunOn}', "
            "    coalesce(household_preferences->'restock'->'lastRunOn', 'null'::jsonb),"
            "    true),"
            "  '{restock,lastRunAdded}', "
            "  coalesce(household_preferences->'restock'->'lastRunAdded', "
            "    'null'::jsonb),"
            "  true) "
            "|| jsonb_strip_nulls(jsonb_build_object("
            "  %s::text, household_preferences -> %s::text, "
            "  %s::text, household_preferences -> %s::text, "
            "  %s::text, household_preferences -> %s::text, "
            "  %s::text, household_preferences -> %s::text)) "
            "where id = %s "
            "returning name, recipe_search_places, household_preferences",
            (
                name,
                places_json,
                prefs_json,
                GROCERY_DEFAULT_STORE_KEY,
                GROCERY_DEFAULT_STORE_KEY,
                GROCERY_USE_USUAL_STORE_KEY,
                GROCERY_USE_USUAL_STORE_KEY,
                SCORE_DEFAULT_KEY,
                SCORE_DEFAULT_KEY,
                AGENTS_DESTRUCTIVE_ALLOWED_KEY,
                AGENTS_DESTRUCTIVE_ALLOWED_KEY,
                household_id,
            ),
            "update household config",
        )


async def plurals_same_food(tx: Tx, household_id: str) -> bool | None:
    with failing_as("load plurals_same_food"):
        found = await tx.maybe_one(
            "select plurals_same_food from public.households where id = %s",
            (household_id,),
            "load plurals_same_food",
        )
    return None if found is None else found.get("plurals_same_food") is True


async def set_plurals_same_food(
    tx: Tx, household_id: str, enabled: bool
) -> bool | None:
    with failing_as("update plurals_same_food"):
        found = await tx.maybe_one(
            "update public.households set plurals_same_food = %s where id = %s "
            "returning plurals_same_food",
            (enabled, household_id),
            "update plurals_same_food",
        )
    return None if found is None else found.get("plurals_same_food") is True


async def location(tx: Tx, household_id: str) -> str | None:
    with failing_as("load household location"):
        found = await tx.maybe_one(
            "select location from public.households where id = %s",
            (household_id,),
            "load household location",
        )
    value = found.get("location") if found else None
    return value if isinstance(value, str) else None


async def set_location(tx: Tx, household_id: str, value: str | None) -> None:
    with failing_as("save household location"):
        await tx.execute(
            "update public.households set location = %s where id = %s",
            (value, household_id),
        )


async def preferences(tx: Tx, household_id: str) -> Any:
    with failing_as("load agents switch"):
        found = await tx.maybe_one(
            "select household_preferences as prefs from public.households "
            "where id = %s",
            (household_id,),
            "load agents switch",
        )
    return None if found is None else found.get("prefs")


async def set_agents_destructive_allowed(
    tx: Tx, household_id: str, allowed: bool
) -> Any:
    with failing_as("save agents switch"):
        found = await tx.maybe_one(
            "update public.households set household_preferences = "
            "coalesce(household_preferences, '{}'::jsonb) "
            "|| jsonb_build_object(%s::text, %s::boolean) "
            "where id = %s returning household_preferences as prefs",
            (AGENTS_DESTRUCTIVE_ALLOWED_KEY, allowed, household_id),
            "save agents switch",
        )
    return None if found is None else found.get("prefs")


# ---- invites


async def list_invites(tx: Tx, household_id: str) -> list[dict[str, Any]]:
    return await tx.rows(
        "select id, household_id, created_by, created_at, expires_at, used_at, used_by "
        "from public.household_invites "
        "where household_id = %s order by created_at desc",
        (household_id,),
    )


async def insert_invite(
    tx: Tx, household_id: str, code_hash: str, created_by: str, expires_at: str
) -> dict[str, Any] | None:
    return await tx.maybe_one(
        "insert into public.household_invites "
        "(household_id, code_hash, created_by, expires_at) values (%s, %s, %s, %s) "
        "returning id, household_id, created_by, created_at, expires_at, used_at, used_by",
        (household_id, code_hash, created_by, expires_at),
        "create household invite",
    )


async def delete_unused_invite(tx: Tx, household_id: str, invite_id: str) -> bool:
    found = await tx.maybe_one(
        "delete from public.household_invites "
        "where id = %s and household_id = %s and used_at is null returning id",
        (invite_id, household_id),
        "revoke household invite",
    )
    return found is not None


# ---- the household's bot token


async def rotate_token(
    tx: Tx, household_id: str, token_hash_hex: str, issued_by: str | None
) -> str | None:
    found = await tx.maybe_one(
        "select public.rotate_household_mcp_token(p_household_id => %s::uuid, "
        "p_token_hash_hex => %s, p_issued_by => %s::uuid) as issued_at",
        (household_id, token_hash_hex, issued_by),
        "rotate household mcp token",
    )
    value = found.get("issued_at") if found else None
    return value if isinstance(value, str) and value else None


# ---- avatars


async def avatar(tx: Tx, household_id: str, user_id: str) -> dict[str, Any] | None:
    """The picture's bytes as bytes (``fetch``: ``json_agg`` would make them hex)."""
    with failing_as("get avatar"):
        found = await tx.fetch(
            "select content_type, bytes, to_json(updated_at)#>>'{}' as updated_at "
            "from public.member_avatars where household_id = %s and user_id = %s",
            (household_id, user_id),
        )
    return found[0] if found else None


async def avatar_versions(tx: Tx, household_id: str) -> dict[str, str]:
    with failing_as("list avatar versions"):
        found = await tx.rows(
            "select user_id, updated_at from public.member_avatars "
            "where household_id = %s",
            (household_id,),
        )
    return {str(r["user_id"]): str(r["updated_at"]) for r in found}


async def set_avatar(
    tx: Tx, household_id: str, user_id: str, content_type: str, data: bytes
) -> dict[str, Any]:
    with failing_as("set avatar"):
        return await tx.one(
            "insert into public.member_avatars "
            "(household_id, user_id, content_type, bytes, updated_at) "
            "values (%s, %s, %s, %s, now()) "
            "on conflict (household_id, user_id) do update "
            "set content_type = excluded.content_type, bytes = excluded.bytes, "
            "updated_at = now() "
            "returning user_id, content_type, updated_at",
            (household_id, user_id, content_type, data),
            "set avatar",
        )


async def delete_avatar(tx: Tx, household_id: str, user_id: str) -> bool:
    with failing_as("delete avatar"):
        found = await tx.maybe_one(
            "delete from public.member_avatars "
            "where household_id = %s and user_id = %s returning user_id",
            (household_id, user_id),
            "delete avatar",
        )
    return found is not None


# ---- AI connections (a person's OAuth tokens, grouped by app)


async def connections(tx: Tx, user_id: str, now_iso: str) -> list[dict[str, Any]]:
    """``connectionsQuery``: live access tokens by client, oldest first. A client id
    that is a uuid names its registered client; the deploy-wide id names none."""
    return await tx.rows(
        "select g.client_id, "
        "(select rc.client_name from public.registered_clients rc "
        " where rc.id = case when g.client_id ~* "
        "'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' "
        " then g.client_id::uuid end) as client_name, "
        "g.first_connected_at, g.last_used_at "
        "from (select t.client_id, min(t.created_at) as first_connected_at, "
        "max(t.last_used_at) as last_used_at from public.oauth_tokens t "
        "where t.user_id = %s and t.expires_at > %s group by t.client_id) g "
        "order by g.first_connected_at, g.client_id",
        (user_id, now_iso),
    )


async def revoke_connection(tx: Tx, user_id: str, client_id: str | None) -> int:
    """Every access and refresh token and unspent code the person holds for the app
    (``None``: the tokens with no recorded app). The caller holds the person's token
    lock (``core/auth/oauth.lock_member_tokens``)."""
    access = await tx.rows(
        "delete from public.oauth_tokens where user_id = %s "
        "and client_id is not distinct from %s returning token",
        (user_id, client_id),
    )
    refresh = await tx.rows(
        "delete from public.refresh_tokens where user_id = %s "
        "and client_id is not distinct from %s returning token",
        (user_id, client_id),
    )
    await tx.execute(
        "delete from public.auth_codes where user_id = %s "
        "and client_id is not distinct from %s",
        (user_id, client_id),
    )
    return len(access) + len(refresh)


# ---- a person leaving


async def delete_user(tx: Tx, user_id: str) -> bool:
    gone = await tx.rows(
        "delete from public.users where id = %s returning id", (user_id,)
    )
    return bool(gone)
