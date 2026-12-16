"""The seam by which a food write reaches the recipes: nothing happens until the
recipes domain installs its function, the foods named are passed once each, and a
failure there is logged and never reaches the writer."""

import logging
from collections.abc import Iterator, Sequence

import pytest

from foodable_api.core import recipe_follow
from foodable_api.core.actor import HouseholdActor
from foodable_api.domains.recipes import service

ACTOR = HouseholdActor("00000000-0000-4000-8000-000000000001")
HOUSEHOLD = "00000000-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def _keep_installed() -> Iterator[None]:  # pyright: ignore[reportUnusedFunction]
    kept = recipe_follow._follow  # pyright: ignore[reportPrivateUsage]
    kept_recipes = recipe_follow._follow_recipes  # pyright: ignore[reportPrivateUsage]
    yield
    recipe_follow.register(kept)
    recipe_follow.register_recipes(kept_recipes)


async def test_nothing_installed_does_nothing() -> None:
    recipe_follow.register(None)
    await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, ["a"])


async def test_it_passes_each_named_food_once_and_skips_the_blank_ones() -> None:
    seen: list[tuple[str, list[str]]] = []

    async def follow(_actor: object, household_id: str, ids: Sequence[str]) -> None:
        seen.append((household_id, list(ids)))

    recipe_follow.register(follow)
    await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, ["b", None, "a", "b", ""])
    await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, [None])
    await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, [])
    assert seen == [(HOUSEHOLD, ["b", "a"])]


async def test_a_failure_is_logged_and_never_reaches_the_writer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def follow(_actor: object, _household: str, _ids: Sequence[str]) -> None:
        raise RuntimeError("the recipes are down")

    recipe_follow.register(follow)
    with caplog.at_level(logging.ERROR):
        await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, ["a"])
    assert "recipes did not follow the write of foods ['a']" in caplog.text


def test_the_recipes_domain_installs_its_follow_at_import() -> None:
    assert recipe_follow._follow is service.resnapshot_for_foods  # pyright: ignore[reportPrivateUsage]


async def test_nothing_installed_for_recipes_does_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    recipe_follow.register_recipes(None)
    with caplog.at_level(logging.ERROR):
        await recipe_follow.after_recipe_write(ACTOR, HOUSEHOLD, ["a"])
    # Not called and not failed: a missing follow would be logged as a failure.
    assert caplog.records == []


async def test_it_passes_each_named_recipe_once_and_skips_the_blank_ones() -> None:
    seen: list[tuple[str, list[str]]] = []

    async def follow(_actor: object, household_id: str, ids: Sequence[str]) -> None:
        seen.append((household_id, list(ids)))

    recipe_follow.register_recipes(follow)
    await recipe_follow.after_recipe_write(ACTOR, HOUSEHOLD, ["b", None, "a", "b", ""])
    await recipe_follow.after_recipe_write(ACTOR, HOUSEHOLD, [None])
    assert seen == [(HOUSEHOLD, ["b", "a"])]


async def test_a_failure_following_recipes_is_logged_and_never_reaches_the_writer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def follow(_actor: object, _household: str, _ids: Sequence[str]) -> None:
        raise RuntimeError("the recipes are down")

    recipe_follow.register_recipes(follow)
    with caplog.at_level(logging.ERROR):
        await recipe_follow.after_recipe_write(ACTOR, HOUSEHOLD, ["a"])
    assert "recipes did not follow the write of recipes ['a']" in caplog.text


def test_the_recipes_domain_installs_its_recipe_follow_at_import() -> None:
    assert recipe_follow._follow_recipes is service.resnapshot_after_write  # pyright: ignore[reportPrivateUsage]
