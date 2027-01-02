"""core/auth/bearer.py: who a bearer is, read from the rows the Bun server writes.

An OAuth access token stored the way ``storeToken`` stores it (an opaque uuid, its
person, a year's expiry, its app) and a household token rotated in through
``rotate_household_mcp_token`` both resolve here, and the Python ``/mcp`` lists tools
for them: the token kind picks the recorded schemas, and the household's api flags
show the gated tools (agents keep their connection across the cutover).
"""

import hashlib
import uuid
from typing import Any

from starlette.requests import Request

from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.auth.bearer import (
    BearerHousehold,
    BearerRefused,
    BearerUser,
    actor_for,
    bearer_viewer,
    lookup_bearer,
)
from foodable_api.core.auth.oauth import token_hash
from foodable_api.core.flags import CACHE
from tests.core.conftest import (
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    seed_household,
    served,
)
from tests.support.mcp import ERA_2025, ERAS, initialize_params, result, rpc
from tests.support.sample_tools import SAMPLE_DOMAIN

HOUSEHOLD_TOKEN = "nt_hh_" + "q" * 43
CLIENT = "00000000-0000-4000-8000-1a0000000001"


def ts_store_token(real: RealDb, user_id: str, client_id: str | None = None) -> str:
    """An access token row as apps/server/src/db/tokens.ts storeToken wrote it (the
    recorded TS calls saw its year-long expiry), its token stored hashed as the api
    stores it."""
    token = str(uuid.uuid4())
    real.execute(
        "insert into public.oauth_tokens (token, user_id, expires_at, client_id) "
        "values (%s, %s, now() + interval '365 days', %s)",
        (token_hash(token), user_id, client_id),
    )
    return token


def ts_rotate_household_token(real: RealDb) -> None:
    real.execute(
        "select public.rotate_household_mcp_token(%s::uuid, %s, %s::uuid)",
        (HOUSEHOLD_ID, hashlib.sha256(HOUSEHOLD_TOKEN.encode()).hexdigest(), OWNER_ID),
    )


async def test_a_ts_written_oauth_token_resolves_to_its_person(real_db: RealDb) -> None:
    seed_household(real_db)
    token = ts_store_token(real_db, MEMBER_ID)
    found = await lookup_bearer(token)
    assert isinstance(found, BearerUser)
    assert found.user_id == MEMBER_ID
    assert await actor_for(found) == UserActor(MEMBER_ID, HOUSEHOLD_ID)


async def test_a_person_with_no_household_acts_with_none(real_db: RealDb) -> None:
    seed_household(real_db)
    found = await lookup_bearer(ts_store_token(real_db, LONER_ID))
    assert isinstance(found, BearerUser)
    assert await actor_for(found) == UserActor(LONER_ID, None)


async def test_the_household_token_resolves_to_its_household(real_db: RealDb) -> None:
    seed_household(real_db)
    ts_rotate_household_token(real_db)
    found = await lookup_bearer(HOUSEHOLD_TOKEN)
    assert isinstance(found, BearerHousehold)
    assert found == BearerHousehold(HOUSEHOLD_ID)
    assert await actor_for(found) == HouseholdActor(HOUSEHOLD_ID)


async def test_an_expired_or_unknown_token_is_invalid(real_db: RealDb) -> None:
    seed_household(real_db)
    token = ts_store_token(real_db, MEMBER_ID)
    real_db.execute(
        "update public.oauth_tokens set expires_at = now() - interval '1 second'"
    )
    assert await lookup_bearer(token) == BearerRefused("invalid")
    assert await lookup_bearer("nobody") == BearerRefused("invalid")


async def test_a_stored_token_copied_from_the_table_signs_nobody_in(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    token = ts_store_token(real_db, MEMBER_ID)
    [(stored,)] = real_db.rows("select token from public.oauth_tokens")
    assert stored == token_hash(token) != token
    assert await lookup_bearer(stored) == BearerRefused("invalid")
    assert isinstance(await lookup_bearer(token), BearerUser)


async def test_a_database_that_cannot_answer_is_unavailable_not_invalid(
    real_db: RealDb,
) -> None:
    from foodable_api.core import db
    from foodable_api.core.db import Pools

    dead = await Pools.open(
        "postgresql://postgres@127.0.0.1:1/foodable", None, connect_timeout=0.5
    )
    db.install(dead)
    try:
        assert await lookup_bearer("anything") == BearerRefused("unavailable")
    finally:
        db.install(real_db.pools)
        await dead.close()


def entry(listing: dict[str, Any], name: str) -> dict[str, Any] | None:
    return next((t for t in listing["tools"] if t["name"] == name), None)


async def test_the_python_mcp_lists_for_a_ts_written_token_and_the_household_token(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    person = ts_store_token(real_db, MEMBER_ID)
    ts_rotate_household_token(real_db)
    real_db.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'mcp-share-links', 'true')",
        (HOUSEHOLD_ID,),
    )
    CACHE.invalidate()
    app = auth_app(real_db, SAMPLE_DOMAIN)
    async with served(app, real_db) as client:
        for era in ERAS:
            as_person = await result(
                client,
                "tools/list",
                era=era,
                headers={"authorization": f"Bearer {person}"},
            )
            as_household = await result(
                client,
                "tools/list",
                era=era,
                headers={"authorization": f"Bearer {HOUSEHOLD_TOKEN}"},
            )
            # with no token the gate answers before any list (tests/mcp/test_gate.py)
            anonymous = await rpc(client, "tools/list", era=era)
            assert anonymous.status_code == 401
            # the household's flag shows the gated tool to its tokens
            assert entry(as_person, "create_share_link") is not None
            assert entry(as_household, "create_share_link") is not None
            # the token kind picks the recorded schema: the bot must name a person
            person_water = entry(as_person, "get_water")
            household_water = entry(as_household, "get_water")
            assert person_water is not None
            assert household_water is not None
            assert "user_id" not in (person_water["inputSchema"].get("required") or [])
            assert "user_id" in household_water["inputSchema"]["required"]
    CACHE.invalidate()


def bearer_request(token: str | None) -> Request:
    headers = [(b"authorization", f"Bearer {token}".encode())] if token else []
    return Request({"type": "http", "headers": headers, "method": "POST"})


async def test_the_viewer_carries_the_caller_its_app_and_its_widget_setting(
    real_db: RealDb,
) -> None:
    """``bearer_viewer`` is who a tool acts for: the person (their own household
    applied) with their OAuth app's name, or the household. Widgets follow the person's
    profile and default on, as ``widgetsEnabledFromProfile`` reads it."""
    seed_household(real_db)
    real_db.execute(
        "insert into public.registered_clients (id, client_name, redirect_uris) "
        "values (%s, 'Claude', array['https://claude.ai/cb'])",
        (CLIENT,),
    )
    member = ts_store_token(real_db, MEMBER_ID, CLIENT)
    owner = ts_store_token(real_db, OWNER_ID)
    ts_rotate_household_token(real_db)
    real_db.execute(
        "insert into public.profiles (user_id, widgets_enabled) values (%s, false)",
        (MEMBER_ID,),
    )
    as_member = await bearer_viewer(bearer_request(member))
    assert (as_member.kind, as_member.actor, as_member.client) == (
        "user",
        UserActor(MEMBER_ID, HOUSEHOLD_ID),
        "Claude",
    )
    assert as_member.widgets is False
    as_owner = await bearer_viewer(bearer_request(owner))
    assert (as_owner.actor, as_owner.client, as_owner.widgets) == (
        UserActor(OWNER_ID, HOUSEHOLD_ID),
        None,
        True,
    )
    as_household = await bearer_viewer(bearer_request(HOUSEHOLD_TOKEN))
    assert (as_household.kind, as_household.actor, as_household.widgets) == (
        "household",
        HouseholdActor(HOUSEHOLD_ID),
        True,
    )
    for nobody in (None, "not-a-token"):
        assert (await bearer_viewer(bearer_request(nobody))).actor is None


async def test_a_person_has_goals_once_they_set_standing_ones(real_db: RealDb) -> None:
    """``buildMcpServer`` links the meal-logged card for a person only when
    ``getNutritionGoals`` finds their goals; the household token always has it."""
    seed_household(real_db)
    member = ts_store_token(real_db, MEMBER_ID)
    owner = ts_store_token(real_db, OWNER_ID)
    ts_rotate_household_token(real_db)
    real_db.execute(
        "insert into public.nutrition_goals (user_id, daily_calories) values (%s, 2000)",
        (OWNER_ID,),
    )
    assert (await bearer_viewer(bearer_request(owner))).goals is True
    assert (await bearer_viewer(bearer_request(member))).goals is False
    assert (await bearer_viewer(bearer_request(HOUSEHOLD_TOKEN))).goals is True


def _last_used(real: RealDb, token: str) -> Any:
    return real.scalar(
        "select last_used_at from public.oauth_tokens where token = %s",
        (token_hash(token),),
    )


async def test_a_persons_token_records_its_use_at_most_every_ten_minutes(
    real_db: RealDb,
) -> None:
    """``recordTokenUse`` in TS's bearer check: a person's token stamps
    ``last_used_at``, unless it was stamped less than ten minutes before; the
    household token has no such column."""
    seed_household(real_db)
    fresh = ts_store_token(real_db, MEMBER_ID)
    recent = ts_store_token(real_db, MEMBER_ID)
    stale = ts_store_token(real_db, OWNER_ID)
    ts_rotate_household_token(real_db)
    for token, ago in ((recent, "5 minutes"), (stale, "11 minutes")):
        real_db.execute(
            "update public.oauth_tokens set last_used_at = now() - %s::interval "
            "where token = %s",
            (ago, token_hash(token)),
        )
    before = {t: _last_used(real_db, t) for t in (fresh, recent, stale)}
    async with served(auth_app(real_db), real_db) as client:
        for token in (fresh, recent, stale, fresh, HOUSEHOLD_TOKEN):
            await result(
                client,
                "tools/list",
                era=ERA_2025,
                headers={"authorization": f"Bearer {token}"},
            )
    assert before[fresh] is None
    stamped = _last_used(real_db, fresh)
    assert stamped is not None
    assert _last_used(real_db, recent) == before[recent]
    assert _last_used(real_db, stale) > before[stale]


async def test_an_initialize_or_ping_only_client_is_stamped_too(
    real_db: RealDb,
) -> None:
    """TS's ``authenticateBearer`` stamps every authenticated ``/mcp`` request, before
    the call is even read: a client that only initializes, or only pings, is
    stamped; an anonymous request or the household token stamps nothing."""
    seed_household(real_db)
    initializes = ts_store_token(real_db, MEMBER_ID)
    pings = ts_store_token(real_db, OWNER_ID)
    ts_rotate_household_token(real_db)
    async with served(auth_app(real_db), real_db) as client:
        await result(
            client,
            "initialize",
            initialize_params(),
            era=ERA_2025,
            headers={"authorization": f"Bearer {initializes}"},
        )
        await result(
            client, "ping", era=ERA_2025, headers={"authorization": f"Bearer {pings}"}
        )
        await result(
            client,
            "ping",
            era=ERA_2025,
            headers={"authorization": f"Bearer {HOUSEHOLD_TOKEN}"},
        )
        await rpc(client, "ping", era=ERA_2025)
    assert _last_used(real_db, initializes) is not None
    assert _last_used(real_db, pings) is not None


async def test_a_stamp_that_fails_never_fails_the_request(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    token = ts_store_token(real_db, MEMBER_ID)
    # Every write to the token fails; its lookup still reads it, so the ping is
    # authenticated, and still answers.
    real_db.execute(
        "create function public.refuse_write() returns trigger language plpgsql "
        "as $$ begin raise exception 'refused'; end $$; "
        "create trigger refuse_write before update on public.oauth_tokens "
        "for each row execute function public.refuse_write()"
    )
    try:
        async with served(auth_app(real_db), real_db) as client:
            answer = await result(
                client,
                "ping",
                era=ERA_2025,
                headers={"authorization": f"Bearer {token}"},
            )
        assert answer == {}
        assert _last_used(real_db, token) is None
    finally:
        real_db.execute(
            "drop trigger refuse_write on public.oauth_tokens; "
            "drop function public.refuse_write()"
        )
