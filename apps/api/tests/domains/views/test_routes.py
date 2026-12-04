"""``/api/v1/views``: each view is its parts, read with one ``viewer()`` (I8, I5)."""

from typing import Any

import pytest

from foodable_api.core.auth import viewer as viewer_module
from foodable_api.core.auth.site_sessions import create_session
from tests.core.conftest import (
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    served,
)

# Each view and the routes that serve its page one resource at a time.
PARTS: dict[str, dict[str, str]] = {
    "/api/v1/views/settings": {"profile": "/api/v1/profile/profiles/me"},
    "/api/v1/views/settings/goals": {
        "profile": "/api/v1/profile/profiles/me",
        "goals": "/api/v1/goals/daily-goals/me",
        "days": "/api/v1/goals/daily-goals/me/days",
    },
    "/api/v1/views/settings/ai-connections": {
        "profile": "/api/v1/profile/profiles/me",
        "connections": "/api/v1/household/ai-connections",
        "permissions": "/api/v1/household/agent-permissions",
        "actions": "/api/v1/agent/actions",
        "members": "/api/v1/household/members",
    },
    "/api/v1/views/settings/household": {
        "profile": "/api/v1/profile/profiles/me",
        "settings": "/api/v1/household/settings",
        "members": "/api/v1/household/members",
    },
    "/api/v1/views/settings/household/invites": {
        "profile": "/api/v1/profile/profiles/me",
        "settings": "/api/v1/household/settings",
        "invites": "/api/v1/household/invites",
    },
}


async def get_all(real: RealDb, user_id: str | None, *paths: str) -> list[Any]:
    """Each path's answer, in order, as ``user_id`` (signed out for None)."""
    async with served(auth_app(real), real) as client:
        if user_id is not None:
            client.cookies.set("nm_session", await create_session(user_id, None, None))
        return [await client.get(path) for path in paths]


@pytest.mark.parametrize("view", sorted(PARTS))
async def test_a_view_is_the_viewer_and_each_part_as_its_own_route_answers(
    seeded: RealDb, view: str
) -> None:
    # A store and a place, so the household view's counts count something.
    seeded.execute(
        "insert into public.grocery_stores (household_id, name) values (%s, 'Corner')",
        (HOUSEHOLD_ID,),
    )
    parts = PARTS[view]
    answers = await get_all(seeded, OWNER_ID, view, "/api/v1/me", *parts.values())
    assert [a.status_code for a in answers] == [200] * len(answers)
    got, me, *one_by_one = (a.json() for a in answers)
    assert got["viewer"] == me
    for (key, _), answer in zip(parts.items(), one_by_one, strict=True):
        assert got["page"][key] == answer, key
    if view.endswith("/household"):
        stores, places = await get_all(
            seeded,
            OWNER_ID,
            "/api/v1/kitchen/stores",
            "/api/v1/kitchen/fridge-locations",
        )
        assert got["page"]["store_count"] == len(stores.json()["stores"]) == 1
        assert got["page"]["place_count"] == len(places.json()["locations"])


@pytest.mark.parametrize("view", sorted(PARTS))
async def test_a_view_resolves_the_viewer_once(
    seeded: RealDb, view: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str | None] = []
    read_session = viewer_module.read_session

    async def counted(token: str | None) -> Any:
        reads.append(token)
        return await read_session(token)

    monkeypatch.setattr(viewer_module, "read_session", counted)
    [answer] = await get_all(seeded, OWNER_ID, view)
    assert answer.status_code == 200
    assert len(reads) == 1


@pytest.mark.parametrize("view", sorted(PARTS))
async def test_without_a_household_a_view_is_the_viewer_alone(
    seeded: RealDb, view: str
) -> None:
    got, me = await get_all(seeded, LONER_ID, view, "/api/v1/me")
    assert got.status_code == 200
    assert got.json() == {"viewer": me.json(), "page": None}
    assert me.json()["household"] is None


@pytest.mark.parametrize("view", sorted(PARTS))
async def test_signed_out_a_view_is_401(seeded: RealDb, view: str) -> None:
    [answer] = await get_all(seeded, None, view)
    assert (answer.status_code, answer.json()["code"]) == (401, "unauthenticated")


async def test_the_invites_view_lists_invites_only_for_who_may_manage_members(
    seeded: RealDb,
) -> None:
    member_view, member_list = await get_all(
        seeded, MEMBER_ID, "/api/v1/views/settings/household/invites",
        "/api/v1/household/invites",
    )  # fmt: skip
    # The page is the Not allowed gate, as the list itself answers.
    assert member_list.status_code == 403
    assert member_view.status_code == 200
    assert member_view.json()["page"]["invites"] is None
    [owner_view] = await get_all(
        seeded, OWNER_ID, "/api/v1/views/settings/household/invites"
    )
    assert owner_view.json()["page"]["invites"] == {"invites": []}
