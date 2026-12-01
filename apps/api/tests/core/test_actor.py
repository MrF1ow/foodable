"""core/actor.py: who a database transaction runs as (I5)."""

from foodable_api.core.actor import (
    HouseholdActor,
    SystemActor,
    UserActor,
    jwt_sub_and_household,
)

HOUSEHOLD = "00000000-0000-4000-8000-020000000001"
USER = "00000000-0000-4000-8000-010000000001"


def test_a_user_carries_her_id_and_household() -> None:
    assert jwt_sub_and_household(UserActor(USER, HOUSEHOLD)) == (USER, HOUSEHOLD)


def test_a_user_without_a_household_has_an_empty_one() -> None:
    assert jwt_sub_and_household(UserActor(USER, None)) == (USER, "")


def test_the_household_token_has_no_person() -> None:
    assert jwt_sub_and_household(HouseholdActor(HOUSEHOLD)) == ("", HOUSEHOLD)


def test_the_system_is_nobody() -> None:
    assert jwt_sub_and_household(SystemActor()) == ("", "")
