"""``/api/v1/profile/profiles/me``: the signed-in person's own settings."""

from typing import Any

import pytest

from foodable_api.core.actor import UserActor
from foodable_api.core.auth.site_sessions import create_session
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    seed_household,
    served,
)

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
PATH = "/api/v1/profile/profiles/me"


@pytest.fixture
def seeded(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    return real_db


async def call(
    real: RealDb, user_id: str, method: str, path: str, body: Any = None
) -> Any:
    token = await create_session(user_id, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, path, json=body)


async def call_raw(
    real: RealDb, user_id: str, method: str, path: str, body: str
) -> Any:
    """A request whose JSON body is written out: ``Infinity``, ``\\u0000`` and a lone
    surrogate's escape are JSON a client can send that ``json=`` cannot."""
    token = await create_session(user_id, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(
            method, path, content=body, headers={"content-type": "application/json"}
        )


# ---- /api/v1/profile/profiles/me


async def test_a_person_with_no_row_reads_every_default(seeded: RealDb) -> None:
    res = await call(seeded, LONER_ID, "GET", PATH)
    assert res.status_code == 200
    assert res.json() == {
        "user_id": LONER_ID,
        "timezone": None,
        "preferred_weight_unit": None,
        "widgets_enabled": True,
        "alcohol_tracking_enabled": False,
        "preferred_drink_unit": None,
        "hidden_nutrients": [],
        "theme": None,
        "show_ai": False,
    }


async def test_a_change_keeps_what_it_leaves_out(seeded: RealDb) -> None:
    first = await call(
        seeded, OWNER_ID, "PATCH", PATH,
        {"timezone": "Europe/Berlin", "preferred_weight_unit": "lb"},
    )  # fmt: skip
    assert first.status_code == 200
    second = await call(
        seeded, OWNER_ID, "PATCH", PATH,
        {"hidden_nutrients": ["sugar", "fiber"], "preferred_weight_unit": None},
    )  # fmt: skip
    body = second.json()
    assert (
        body["timezone"],
        body["preferred_weight_unit"],
        body["hidden_nutrients"],
    ) == ("Europe/Berlin", None, ["fiber", "sugar"])


async def test_a_bad_zone_or_clearing_a_required_setting_is_refused(
    seeded: RealDb,
) -> None:
    zone = await call(seeded, OWNER_ID, "PATCH", PATH, {"timezone": "Mars/Base"})
    assert zone.status_code == 422
    cleared = await call(seeded, OWNER_ID, "PATCH", PATH, {"widgets_enabled": None})
    assert (cleared.status_code, cleared.json()["detail"]) == (
        422,
        "widgets_enabled cannot be cleared.",
    )
    assert seeded.scalar("select count(*) from public.profiles") == 0


async def test_a_stranger_is_not_signed_in(seeded: RealDb) -> None:
    async with served(auth_app(seeded), seeded) as client:
        res = await client.get(PATH)
    assert res.status_code == 401


# ---- z.boolean(): true and false only


@pytest.mark.parametrize(
    "body",
    ['{"widgets_enabled": "true"}', '{"alcohol_tracking_enabled": 1}'],
)
async def test_a_switch_takes_only_true_or_false(seeded: RealDb, body: str) -> None:
    res = await call_raw(seeded, OWNER_ID, "PATCH", "/api/v1/profile/profiles/me", body)
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "invalid_input"


# ---- /api/v1/profile/profiles/me/hidden-nutrients/{nutrient}


async def test_one_switch_merges_into_the_hidden_list(seeded: RealDb) -> None:
    hidden = f"{PATH}/hidden-nutrients"
    for nutrient in ("caffeine", "sugar", "fiber", "sugar"):
        res = await call(
            seeded, OWNER_ID, "PUT", f"{hidden}/{nutrient}", {"hidden": True}
        )
        assert res.status_code == 200, res.text
    assert res.json()["hidden_nutrients"] == ["fiber", "sugar", "caffeine"]
    shown = await call(seeded, OWNER_ID, "PUT", f"{hidden}/sugar", {"hidden": False})
    assert shown.json()["hidden_nutrients"] == ["fiber", "caffeine"]
    # Stored merged and in order, as the TS write kept it.
    assert seeded.scalar(
        "select hidden_nutrients from public.profiles where user_id = %s", (OWNER_ID,)
    ) == ["caffeine", "fiber"]


async def test_only_a_hideable_nutrient_has_a_switch(seeded: RealDb) -> None:
    res = await call(
        seeded, OWNER_ID, "PUT", f"{PATH}/hidden-nutrients/alcohol", {"hidden": True}
    )
    assert (res.status_code, res.json()["code"]) == (422, "invalid_input")


# ---- Show AI: the person's own switch, off until they turn it on


async def test_show_ai_is_read_and_written_by_the_signed_in_person_for_themselves(
    seeded: RealDb,
) -> None:
    assert (await call(seeded, OWNER_ID, "GET", PATH)).json()["show_ai"] is False
    turned_on = await call(seeded, OWNER_ID, "PATCH", PATH, {"show_ai": True})
    assert (turned_on.status_code, turned_on.json()["show_ai"]) == (200, True)
    assert (await call(seeded, OWNER_ID, "GET", PATH)).json()["show_ai"] is True
    # Nobody else's switch moved: the admin has no row and reads off.
    assert (await call(seeded, ADMIN_ID, "GET", PATH)).json()["show_ai"] is False
    assert seeded.rows(
        "select user_id::text, show_ai from public.profiles order by user_id"
    ) == [(OWNER_ID, True)]
    turned_off = await call(seeded, OWNER_ID, "PATCH", PATH, {"show_ai": False})
    assert turned_off.json()["show_ai"] is False


@pytest.mark.parametrize(
    "body",
    [
        {"timezone": "Europe/Berlin"},
        {"hidden_nutrients": ["sugar"], "widgets_enabled": False},
        {},
    ],
)
async def test_a_change_that_does_not_name_show_ai_leaves_it_as_it_is(
    seeded: RealDb, body: dict[str, Any]
) -> None:
    await call(seeded, OWNER_ID, "PATCH", PATH, {"show_ai": True})
    res = await call(seeded, OWNER_ID, "PATCH", PATH, body)
    assert (res.status_code, res.json()["show_ai"]) == (200, True)
    assert seeded.scalar(
        "select show_ai from public.profiles where user_id = %s", (OWNER_ID,)
    )


@pytest.mark.parametrize(
    "body",
    [
        '{"show_ai": "true"}',
        '{"show_ai": 1}',
        '{"show_ai": 0}',
        '{"show_ai": "on"}',
        '{"show_ai": []}',
        '{"show_ai": null}',
    ],
)
async def test_show_ai_takes_only_true_or_false_and_cannot_be_cleared(
    seeded: RealDb, body: str
) -> None:
    res = await call_raw(seeded, OWNER_ID, "PATCH", PATH, body)
    assert (res.status_code, res.json()["code"]) == (422, "invalid_input")
    assert seeded.scalar("select count(*) from public.profiles") == 0


async def test_a_member_s_switch_is_their_own_and_the_route_has_no_way_to_name_another(
    seeded: RealDb,
) -> None:
    res = await call(
        seeded,
        MEMBER_ID,
        "PATCH",
        PATH,
        {"show_ai": True, "user_id": OWNER_ID},
    )
    assert (res.status_code, res.json()["user_id"]) == (200, MEMBER_ID)
    assert seeded.rows(
        "select user_id::text, show_ai from public.profiles order by user_id"
    ) == [(MEMBER_ID, True)]
