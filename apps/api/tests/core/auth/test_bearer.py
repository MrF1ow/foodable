"""core/auth/bearer.py: who a bearer is, read from the rows the Bun server writes.

An OAuth access token stored the way ``storeToken`` stores it (an opaque uuid, its
person, a year's expiry, its app) and a household token rotated in through
``rotate_household_mcp_token`` both resolve here, and the Python ``/mcp`` lists tools
for them: the token kind picks the recorded schemas, and the household's api flags
show the gated tools (Q78: agents keep their connection across the cutover).
"""

import hashlib
import uuid
from typing import Any

from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.auth.bearer import (
    BearerHousehold,
    BearerRefused,
    BearerUser,
    actor_for,
    lookup_bearer,
)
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
from tests.support.mcp import ERAS, result
from tests.support.sample_tools import SAMPLE_DOMAIN

HOUSEHOLD_TOKEN = "nt_hh_" + "q" * 43


def ts_store_token(real: RealDb, user_id: str, client_id: str | None = None) -> str:
    """An access token row exactly as apps/server/src/db/tokens.ts storeToken writes."""
    token = str(uuid.uuid4())
    real.execute(
        "insert into public.oauth_tokens (token, user_id, expires_at, client_id) "
        "values (%s, %s, now() + interval '365 days', %s)",
        (token, user_id, client_id),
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
            anonymous = await result(client, "tools/list", era=era)
            # the household's flag shows the gated tool to its tokens only
            assert entry(as_person, "create_share_link") is not None
            assert entry(as_household, "create_share_link") is not None
            assert entry(anonymous, "create_share_link") is None
            # the token kind picks the recorded schema: the bot must name a person
            person_water = entry(as_person, "get_water")
            household_water = entry(as_household, "get_water")
            assert person_water is not None
            assert household_water is not None
            assert "user_id" not in (person_water["inputSchema"].get("required") or [])
            assert "user_id" in household_water["inputSchema"]["required"]
    CACHE.invalidate()
