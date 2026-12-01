"""core/flags.py: the registry, values with fallbacks, the 10 s cache, route gates."""

from typing import Any

import pytest
from fastapi import APIRouter

from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.errors import ApiError
from foodable_api.core.flags import (
    CACHE,
    FLAGS,
    FlagCache,
    enabled_api_flags,
    flag_name_problem,
    flag_values,
    gated_route,
    is_enabled,
    ui_flags,
)
from tests.core.conftest import (
    HOUSEHOLD_ID,
    MEMBER_ID,
    OTHER_HOUSEHOLD_ID,
    RealDb,
    auth_app,
    seed_household,
    served,
)

FALLBACKS = {
    "off-lookups": True,
    "recipe-link-reader": True,
    "barcode-camera": True,
    "restock-runner": True,
    "mcp-share-links": False,
}


def set_value(real: RealDb, household: str, name: str, value: str) -> None:
    real.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, %s, %s::jsonb) on conflict (household_id, name) "
        "do update set value = excluded.value",
        (household, name, value),
    )


def test_the_registry_is_todays_five_flags_with_their_fallbacks() -> None:
    assert {name: flag.fallback for name, flag in FLAGS.items()} == FALLBACKS


def test_mcp_share_links_has_both_scopes_and_each_flag_at_least_one() -> None:
    assert FLAGS["mcp-share-links"].scopes == {"ui", "api"}
    assert FLAGS["barcode-camera"].scopes == {"ui"}
    for flag in FLAGS.values():
        assert flag.scopes
        assert flag.scopes <= {"ui", "api"}


def test_every_flag_name_is_kebab_case_and_the_check_refuses_others() -> None:
    assert [flag_name_problem(n) for n in FLAGS] == [None] * len(FLAGS)
    for bad in ("mcp_share_links", "McpShare", "trailing-", "-lead", "a--b", ""):
        assert flag_name_problem(bad) is not None


async def test_no_row_is_the_fallback_and_a_row_wins(real_db: RealDb) -> None:
    seed_household(real_db)
    assert await flag_values(HOUSEHOLD_ID) == FALLBACKS
    set_value(real_db, HOUSEHOLD_ID, "mcp-share-links", "true")
    set_value(real_db, HOUSEHOLD_ID, "off-lookups", "false")
    CACHE.invalidate()
    values = await flag_values(HOUSEHOLD_ID)
    assert values["mcp-share-links"] is True
    assert values["off-lookups"] is False
    # another household keeps its fallbacks
    assert await flag_values(OTHER_HOUSEHOLD_ID) == FALLBACKS
    assert await flag_values(None) == FALLBACKS


async def test_a_value_that_is_not_a_boolean_or_an_unknown_name_is_ignored(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    set_value(real_db, HOUSEHOLD_ID, "mcp-share-links", '"yes"')
    set_value(real_db, HOUSEHOLD_ID, "retired-flag", "true")
    assert await flag_values(HOUSEHOLD_ID) == FALLBACKS


async def test_ui_and_api_views_split_by_scope(real_db: RealDb) -> None:
    seed_household(real_db)
    set_value(real_db, HOUSEHOLD_ID, "mcp-share-links", "true")
    assert await ui_flags(HOUSEHOLD_ID) == {
        "barcode-camera": True,
        "mcp-share-links": True,
    }
    assert await enabled_api_flags(HOUSEHOLD_ID) == {
        "off-lookups",
        "recipe-link-reader",
        "restock-runner",
        "mcp-share-links",
    }


async def test_values_are_cached_for_the_ttl_then_read_again(real_db: RealDb) -> None:
    seed_household(real_db)
    now = [100.0]
    cache = FlagCache(ttl=10, clock=lambda: now[0])
    assert (await cache.stored(HOUSEHOLD_ID)) == {}
    set_value(real_db, HOUSEHOLD_ID, "mcp-share-links", "true")
    now[0] += 9.9
    assert (await cache.stored(HOUSEHOLD_ID)) == {}
    now[0] += 0.2
    assert (await cache.stored(HOUSEHOLD_ID)) == {"mcp-share-links": True}
    set_value(real_db, HOUSEHOLD_ID, "mcp-share-links", "false")
    cache.invalidate(HOUSEHOLD_ID)
    assert (await cache.stored(HOUSEHOLD_ID)) == {"mcp-share-links": False}


async def test_an_unknown_flag_is_refused(real_db: RealDb) -> None:
    with pytest.raises(ApiError):
        await is_enabled("no-such-flag", HOUSEHOLD_ID)
    with pytest.raises(ApiError):
        gated_route("no-such-flag")
    with pytest.raises(ValueError, match="no api scope"):
        gated_route("barcode-camera")


gated = APIRouter(prefix="/api/v1/share-links")


@gated.get(
    "",
    operation_id="probes_list_share_links",
    dependencies=[gated_route("mcp-share-links")],
)
async def share_links() -> list[str]:
    return []


async def test_a_gated_route_is_404_while_its_flag_is_off(real_db: RealDb) -> None:
    seed_household(real_db)
    app: Any = auth_app(real_db)
    app.include_router(gated)
    token = await create_session(MEMBER_ID, None, None)
    async with served(app, real_db) as client:
        client.cookies.set("nm_session", token)
        off = await client.get("/api/v1/share-links")
        set_value(real_db, HOUSEHOLD_ID, "mcp-share-links", "true")
        CACHE.invalidate()
        on = await client.get("/api/v1/share-links")
    assert (off.status_code, off.json()["code"]) == (404, "not_found")
    assert (on.status_code, on.json()) == (200, [])
