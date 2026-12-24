"""core/flags.py: the registry, values with fallbacks, the 10 s cache, route gates."""

import uuid
from typing import Any

import pytest
from fastapi import APIRouter

from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.errors import ApiError
from foodable_api.core.flags import (
    CACHE,
    FLAGS,
    Flag,
    FlagCache,
    configure_overlay,
    enabled_api_flags,
    env_overlay,
    flag_name_problem,
    flag_values,
    gated_route,
    is_enabled,
    parse_foodable_flags,
    ui_flags,
)
from foodable_api.domains.recipes.service import hash_share_token, mint_share_token
from tests.core.conftest import (
    HOUSEHOLD_ID,
    MEMBER_ID,
    OTHER_HOUSEHOLD_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    seed_household,
    served,
)
from tests.support.mcp import ERA_2025, result

FALLBACKS = {
    "recipe-link-reader": True,
    "barcode-camera": True,
    "restock-runner": True,
    "mcp-share-links": False,
    "off-follow": False,
    "strict-macros": False,
}


def set_value(real: RealDb, household: str, name: str, value: str) -> None:
    real.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, %s, %s::jsonb) on conflict (household_id, name) "
        "do update set value = excluded.value",
        (household, name, value),
    )


def test_the_registry_is_todays_flags_with_their_fallbacks() -> None:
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
    assert "off-lookups" not in values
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


# ---- FOODABLE_FLAGS: the local overlay
#
# On 767f9128 ``FOODABLE_FLAGS=<flag>:all|off|internal`` changed what a local stack
# did (apps/server/src/flags.ts). The api is now the evaluator, so it reads the
# overlay with the same rules: a listed flag takes its mode over the owner's row and
# the fallback; an unlisted one is the row, else the fallback. The platform's own
# flag service is retired, so nothing else turns the overlay off.


@pytest.fixture
def no_overlay() -> Any:
    yield
    configure_overlay({})


def test_foodable_flags_parse_as_the_bun_app_parses_them(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rules, warnings = parse_foodable_flags(
        "  barcode-camera:OFF , ,mcp-share-links: all ,bad,:all,ui-v2:all,"
        "restock-runner:maybe,mcp-share-links:internal,bad"
    )
    assert rules == {"barcode-camera": "off", "mcp-share-links": "internal"}
    assert warnings == [
        '[flags] FOODABLE_FLAGS: ignoring malformed entry "bad"',
        '[flags] FOODABLE_FLAGS: ignoring malformed entry ":all"',
        '[flags] FOODABLE_FLAGS: unknown flag "ui-v2", ignoring',
        '[flags] FOODABLE_FLAGS: unknown mode "maybe" for restock-runner, ignoring',
        '[flags] FOODABLE_FLAGS: duplicate "mcp-share-links", last wins',
    ]
    assert [r.getMessage() for r in caplog.records] == warnings
    assert parse_foodable_flags("   ") == ({}, [])


def test_foodable_flags_alone_is_the_overlay() -> None:
    assert env_overlay(" mcp-share-links:all ") == {"mcp-share-links": "all"}
    assert env_overlay("   ") == {}
    assert env_overlay(None) == {}


async def test_a_listed_flag_takes_its_mode_over_the_owners_row(
    real_db: RealDb, no_overlay: Any
) -> None:
    seed_household(real_db)
    set_value(real_db, HOUSEHOLD_ID, "mcp-share-links", "false")
    set_value(real_db, HOUSEHOLD_ID, "restock-runner", "false")
    CACHE.invalidate()
    configure_overlay({"barcode-camera": "off", "mcp-share-links": "all"})
    values = await flag_values(HOUSEHOLD_ID)
    assert values == {
        **FALLBACKS,
        "barcode-camera": False,
        "mcp-share-links": True,
        "restock-runner": False,
    }
    assert await flag_values(None) == {
        **FALLBACKS,
        "barcode-camera": False,
        "mcp-share-links": True,
    }
    configure_overlay({})
    assert (await flag_values(HOUSEHOLD_ID))["mcp-share-links"] is False


async def test_internal_is_on_for_a_household_or_the_owner_as_on_the_bun_app(
    real_db: RealDb, no_overlay: Any
) -> None:
    seed_household(real_db)
    configure_overlay({"restock-runner": "internal", "mcp-share-links": "internal"})
    # household unit: on for any household, off without one
    assert (await flag_values(HOUSEHOLD_ID))["restock-runner"] is True
    assert (await flag_values(None))["restock-runner"] is False
    # user unit: on only for a role that may view owner-only flags
    assert (await flag_values(HOUSEHOLD_ID, "owner"))["mcp-share-links"] is True
    assert (await flag_values(HOUSEHOLD_ID, "member"))["mcp-share-links"] is False
    assert (await flag_values(HOUSEHOLD_ID))["mcp-share-links"] is False


async def test_the_app_reads_foodable_flags_at_boot_and_me_shows_it(
    real_db: RealDb, no_overlay: Any
) -> None:
    seed_household(real_db)
    app: Any = auth_app(real_db, FOODABLE_FLAGS="barcode-camera:off")
    token = await create_session(MEMBER_ID, None, None)
    async with served(app, real_db) as client:
        client.cookies.set("nm_session", token)
        overlaid = (await client.get("/api/v1/me")).json()["flags"]["ui"]
    assert overlaid == {"barcode-camera": False, "mcp-share-links": False}


# ---- one answer per viewer
#
# On 767f9128 ``evaluateInternal`` read the viewer's role everywhere the flag was
# checked: the site's pages, its gated routes, the MCP tool list (a person's token
# carried their role) and a public link (its creator's role). The api gives the same
# answer in ``/me``, a gated route, the tool list and a share view.


def _share_link(real: RealDb, created_by: str | None) -> str:
    token = mint_share_token()
    real.execute(
        "insert into public.share_links (id, household_id, kind, target_id, "
        "token_hash, created_by) values (gen_random_uuid(), %s, 'grocery_list', "
        "null, %s, %s)",
        (HOUSEHOLD_ID, hash_share_token(token), created_by),
    )
    return token


def _oauth_token(real: RealDb, user_id: str) -> str:
    token = str(uuid.uuid4())
    real.execute(
        "insert into public.oauth_tokens (token, user_id, expires_at) "
        "values (%s, %s, now() + interval '365 days')",
        (token, user_id),
    )
    return token


async def test_internal_gives_each_viewer_one_answer_in_me_routes_tools_and_links(
    real_db: RealDb, no_overlay: Any
) -> None:
    seed_household(real_db)
    app: Any = auth_app(real_db, FOODABLE_FLAGS="mcp-share-links:internal")
    seen: dict[str, tuple[bool, int, bool]] = {}
    async with served(app, real_db) as client:
        for who, user_id in (("owner", OWNER_ID), ("member", MEMBER_ID)):
            client.cookies.set("nm_session", await create_session(user_id, None, None))
            me = (await client.get("/api/v1/me")).json()["flags"]["ui"]
            links = await client.get("/api/v1/recipes/share-links")
            client.cookies.clear()
            tools = await result(
                client,
                "tools/list",
                era=ERA_2025,
                headers={"authorization": f"Bearer {_oauth_token(real_db, user_id)}"},
            )
            names = {tool["name"] for tool in tools["tools"]}
            seen[who] = (
                me["mcp-share-links"],
                links.status_code,
                "create_share_link" in names,
            )
        by_owner = await client.get(
            f"/api/v1/recipes/share-views/{_share_link(real_db, OWNER_ID)}"
        )
        by_member = await client.get(
            f"/api/v1/recipes/share-views/{_share_link(real_db, MEMBER_ID)}"
        )
    assert seen == {"owner": (True, 200, True), "member": (False, 404, False)}
    # a public link is judged as its creator, as ``shareLinksEnabledFor`` did
    assert (by_owner.status_code, by_member.status_code) == (200, 404)
    # the overlay changes no stored row
    rows = real_db.rows("select name from public.feature_flag_values")
    assert rows == []


async def test_off_follow_reads_off_until_the_owner_switches_it_on(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    assert FLAGS["off-follow"] == Flag(
        frozenset({"api"}),
        "temporary",
        "household",
        False,
        FLAGS["off-follow"].why,
    )
    # no row, a stored value that is no boolean, and a household beside it
    assert (await flag_values(HOUSEHOLD_ID))["off-follow"] is False
    set_value(real_db, HOUSEHOLD_ID, "off-follow", '"on"')
    CACHE.invalidate()
    assert (await flag_values(HOUSEHOLD_ID))["off-follow"] is False
    set_value(real_db, HOUSEHOLD_ID, "off-follow", "true")
    CACHE.invalidate()
    assert (await flag_values(HOUSEHOLD_ID))["off-follow"] is True
    assert (await flag_values(OTHER_HOUSEHOLD_ID))["off-follow"] is False
    assert await flag_values(None) == FALLBACKS


async def test_strict_macros_reads_off_until_the_owner_switches_it_on(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    assert FLAGS["strict-macros"] == Flag(
        frozenset({"api"}),
        "temporary",
        "household",
        False,
        FLAGS["strict-macros"].why,
    )
    assert "four macro fields" in FLAGS["strict-macros"].why
    assert (await flag_values(HOUSEHOLD_ID))["strict-macros"] is False
    set_value(real_db, HOUSEHOLD_ID, "strict-macros", "true")
    CACHE.invalidate()
    assert (await flag_values(HOUSEHOLD_ID))["strict-macros"] is True
    assert (await flag_values(OTHER_HOUSEHOLD_ID))["strict-macros"] is False
    assert await flag_values(None) == FALLBACKS
