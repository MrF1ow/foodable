"""``/api/v1/flags``: the owner reads and switches flags; nobody else does."""

from typing import Any

import pytest

from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.flags import configure_overlay
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OTHER_HOUSEHOLD_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    seed_household,
    served,
)


@pytest.fixture
def app(real_db: RealDb) -> Any:
    seed_household(real_db)
    return auth_app(real_db)


async def call(
    real: RealDb, app: Any, user_id: str, method: str, path: str, body: Any = None
) -> Any:
    token = await create_session(user_id, None, None)
    async with served(app, real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, path, json=body)


async def test_the_owner_lists_every_flag_on_its_fallback(
    real_db: RealDb, app: Any
) -> None:
    res = await call(real_db, app, OWNER_ID, "GET", "/api/v1/flags")
    assert res.status_code == 200
    flags = {f["name"]: f for f in res.json()["flags"]}
    assert list(flags) == [
        "recipe-link-reader",
        "barcode-camera",
        "restock-runner",
        "mcp-share-links",
        "off-follow",
        "strict-macros",
    ]
    share = flags["mcp-share-links"]
    assert share == {
        "name": "mcp-share-links",
        "scopes": ["api", "ui"],
        "kind": "temporary",
        "unit": "user",
        "why": share["why"],
        "fallback": False,
        "value": False,
        "is_set": False,
        "set_by_environment": False,
        "updated_at": None,
        "updated_by": None,
    }


async def test_me_carries_each_api_scope_switch_for_the_webs_ts_areas(
    real_db: RealDb, app: Any
) -> None:
    """The web's own paths (log search, link import) read the
    owner's api-scope switches from ``/me``, on and off."""
    token = await create_session(OWNER_ID, None, None)
    names = ("recipe-link-reader", "restock-runner")
    async with served(app, real_db) as client:
        client.cookies.set("nm_session", token)
        for value in (False, True):
            for name in names:
                res = await client.put(f"/api/v1/flags/{name}", json={"value": value})
                assert res.status_code == 200
            api = (await client.get("/api/v1/me")).json()["flags"]["api"]
            assert {n: api[n] for n in names} == dict.fromkeys(names, value)


async def test_the_owner_switches_a_flag_and_the_viewer_sees_it_at_once(
    real_db: RealDb, app: Any
) -> None:
    token = await create_session(OWNER_ID, None, None)
    async with served(app, real_db) as client:
        client.cookies.set("nm_session", token)
        before = (await client.get("/api/v1/me")).json()["flags"]["ui"]
        res = await client.put("/api/v1/flags/mcp-share-links", json={"value": True})
        after = (await client.get("/api/v1/me")).json()["flags"]["ui"]
    assert before["mcp-share-links"] is False
    assert res.status_code == 200
    body = res.json()
    assert (body["value"], body["is_set"], body["updated_by"]) == (True, True, OWNER_ID)
    assert body["updated_at"].endswith("+00:00")
    assert after["mcp-share-links"] is True
    assert real_db.rows(
        "select household_id::text, name, value::text from public.feature_flag_values"
    ) == [(HOUSEHOLD_ID, "mcp-share-links", "true")]


@pytest.mark.parametrize("user_id", [ADMIN_ID, MEMBER_ID])
async def test_nobody_but_the_owner_may_read_or_switch_flags(
    real_db: RealDb, app: Any, user_id: str
) -> None:
    for method, body in (("GET", None), ("PUT", {"value": True})):
        path = (
            "/api/v1/flags" if method == "GET" else "/api/v1/flags/recipe-link-reader"
        )
        res = await call(real_db, app, user_id, method, path, body)
        assert (res.status_code, res.json()["code"]) == (403, "forbidden")
        assert res.json()["detail"] == "Only the household owner can do that."
    assert real_db.scalar("select count(*) from public.feature_flag_values") == 0


async def test_a_person_without_a_household_gets_no_household(
    real_db: RealDb, app: Any
) -> None:
    res = await call(real_db, app, LONER_ID, "GET", "/api/v1/flags")
    assert (res.status_code, res.json()["code"]) == (403, "no_household")


async def test_signed_out_is_401(real_db: RealDb, app: Any) -> None:
    async with served(app, real_db) as client:
        res = await client.get("/api/v1/flags")
    assert (res.status_code, res.json()["code"]) == (401, "unauthenticated")


async def test_an_unknown_flag_or_a_non_boolean_is_refused(
    real_db: RealDb, app: Any
) -> None:
    unknown = await call(
        real_db, app, OWNER_ID, "PUT", "/api/v1/flags/no-such-flag", {"value": True}
    )
    assert (unknown.status_code, unknown.json()["code"]) == (404, "unknown_flag")
    for bad in ({"value": "true"}, {"value": 1}, {}):
        res = await call(
            real_db, app, OWNER_ID, "PUT", "/api/v1/flags/recipe-link-reader", bad
        )
        assert (res.status_code, res.json()["code"]) == (422, "invalid_input")
    token = await create_session(OWNER_ID, None, None)
    async with served(app, real_db) as client:
        client.cookies.set("nm_session", token)
        deep = await client.put(
            "/api/v1/flags/recipe-link-reader",
            content="[" * 200_000 + "]" * 200_000,
            headers={"content-type": "application/json"},
        )
    assert (deep.status_code, deep.json()["code"]) == (400, "bad_request")


async def test_one_households_owner_never_reaches_anothers_values(
    real_db: RealDb, app: Any
) -> None:
    real_db.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'mcp-share-links', 'true')",
        (OTHER_HOUSEHOLD_ID,),
    )
    mine = await call(real_db, app, OWNER_ID, "GET", "/api/v1/flags")
    assert {f["name"]: f["value"] for f in mine.json()["flags"]}[
        "mcp-share-links"
    ] is False
    theirs = await call(real_db, app, OTHER_OWNER_ID, "GET", "/api/v1/flags")
    assert {f["name"]: f["value"] for f in theirs.json()["flags"]}[
        "mcp-share-links"
    ] is True
    await call(
        real_db, app, OWNER_ID, "PUT", "/api/v1/flags/mcp-share-links", {"value": False}
    )
    assert real_db.rows(
        "select household_id::text, value::text from public.feature_flag_values "
        "order by household_id"
    ) == [(HOUSEHOLD_ID, "false"), (OTHER_HOUSEHOLD_ID, "true")]


async def test_a_flag_the_environment_decides_shows_that_value_and_says_so(
    real_db: RealDb,
) -> None:
    """With ``FOODABLE_FLAGS`` deciding a flag, Settings > Flags lists
    the value the app uses and says the environment set it; the owner's own row is
    kept as it was, and a flag the overlay leaves alone reads as before."""
    seed_household(real_db)
    real_db.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'recipe-link-reader', 'false')",
        (HOUSEHOLD_ID,),
    )
    app: Any = auth_app(
        real_db, FOODABLE_FLAGS="recipe-link-reader:all,mcp-share-links:internal"
    )
    try:
        res = await call(real_db, app, OWNER_ID, "GET", "/api/v1/flags")
    finally:
        configure_overlay({})
    flags = {f["name"]: f for f in res.json()["flags"]}
    seen = {
        name: (f["value"], f["is_set"], f["set_by_environment"])
        for name, f in flags.items()
    }
    assert seen == {
        # the overlay's all beats the owner's Off, whose row stays
        "recipe-link-reader": (True, True, True),
        # internal is on for the owner
        "mcp-share-links": (True, False, True),
        "barcode-camera": (True, False, False),
        "restock-runner": (True, False, False),
        # nothing overlays it and nobody has switched it on
        "off-follow": (False, False, False),
        "strict-macros": (False, False, False),
    }
    rows = real_db.rows(
        "select name, value from public.feature_flag_values where household_id = %s",
        (HOUSEHOLD_ID,),
    )
    assert rows == [("recipe-link-reader", False)]
