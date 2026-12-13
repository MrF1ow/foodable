"""``/api/v1/settings/notification-settings``: a person's notification settings."""

from typing import Any

import pytest

from foodable_api.core.actor import UserActor
from foodable_api.core.auth.site_sessions import create_session
from tests.core.conftest import (
    HOUSEHOLD_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    seed_household,
    served,
)

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
PATH = "/api/v1/settings/notification-settings"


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


def prefs(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select user_id::text, kind, enabled from public.notification_prefs "
        "order by user_id, kind"
    )


# ---- /api/v1/settings


async def test_every_kind_reads_its_default_until_the_person_chooses(
    seeded: RealDb,
) -> None:
    res = await call(seeded, OWNER_ID, "GET", PATH)
    assert res.status_code == 200
    assert [
        (s["kind"], s["label"], s["enabled"], s["can_turn_off"])
        for s in res.json()["settings"]
    ] == [
        ("allergens", "Allergens", True, False),
        ("food_expiring", "Food expiring", True, True),
        ("running_low", "Running low", True, True),
        ("weigh_in_due", "Weigh-in due", True, True),
        ("recipe_changes", "Recipe changes by others", False, True),
        ("new_usuals", "New usual products", False, True),
    ]


async def test_a_choice_off_the_default_is_a_row_and_back_on_it_is_none(
    seeded: RealDb,
) -> None:
    off = await call(
        seeded, MEMBER_ID, "PUT", f"{PATH}/running_low", {"enabled": False}
    )
    assert off.status_code == 200
    assert off.json() == {
        "kind": "running_low",
        "label": "Running low",
        "enabled": False,
        "can_turn_off": True,
    }
    assert prefs(seeded) == [(MEMBER_ID, "running_low", False)]
    on = await call(seeded, MEMBER_ID, "PUT", f"{PATH}/running_low", {"enabled": True})
    assert on.json()["enabled"] is True
    assert prefs(seeded) == []


async def test_a_choice_for_the_kind_nothing_sends_any_more_is_ignored_without_error(
    seeded: RealDb,
) -> None:
    """An agent that read the old list echoes its settings back: the kind nothing
    sends is answered as off and stores nothing."""
    res = await call(
        seeded, OWNER_ID, "PUT", f"{PATH}/week_plan_changes", {"enabled": True}
    )
    assert res.status_code == 200
    assert res.json() == {
        "kind": "week_plan_changes",
        "label": "Week plan changes",
        "enabled": False,
        "can_turn_off": True,
    }
    assert prefs(seeded) == []


async def test_allergens_cannot_be_turned_off(seeded: RealDb) -> None:
    res = await call(seeded, OWNER_ID, "PUT", f"{PATH}/allergens", {"enabled": False})
    assert res.status_code == 422
    assert res.json()["detail"] == "Allergen notifications can't be turned off."
    assert prefs(seeded) == []


async def test_an_unknown_kind_is_refused(seeded: RealDb) -> None:
    res = await call(seeded, OWNER_ID, "PUT", f"{PATH}/fireworks", {"enabled": True})
    assert res.status_code == 422
