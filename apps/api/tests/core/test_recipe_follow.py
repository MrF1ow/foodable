"""The seam by which a food write reaches the recipes: nothing happens until the
recipes domain installs its function, the foods named are passed once each, and a
failure there is logged and never reaches the writer."""

import asyncio
import contextvars
import logging
from collections.abc import Iterator, Sequence

import pytest

from foodable_api.core import recipe_follow
from foodable_api.core.actor import HouseholdActor
from foodable_api.domains.nutrition import service as nutrition_service
from foodable_api.domains.recipes import service

ACTOR = HouseholdActor("00000000-0000-4000-8000-000000000001")
HOUSEHOLD = "00000000-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def _keep_installed() -> Iterator[None]:  # pyright: ignore[reportUnusedFunction]
    kept = recipe_follow._follow  # pyright: ignore[reportPrivateUsage]
    kept_recipes = recipe_follow._follow_recipes  # pyright: ignore[reportPrivateUsage]
    kept_items = getattr(recipe_follow, "_follow_items", None)
    kept_refresh = recipe_follow._refresh  # pyright: ignore[reportPrivateUsage]
    recipe_follow._noted.set(None)  # pyright: ignore[reportPrivateUsage]
    yield
    recipe_follow.register(kept)
    recipe_follow.register_recipes(kept_recipes)
    if hasattr(recipe_follow, "register_items"):
        recipe_follow.register_items(kept_items)
    recipe_follow.register_fallbacks(kept_refresh)
    recipe_follow._noted.set(None)  # pyright: ignore[reportPrivateUsage]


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


# ---- the food items of meals ----------------------------------------------------


async def test_the_food_items_are_told_the_same_foods_once_as_the_recipes() -> None:
    seen = _record_follows()
    items: list[tuple[str, list[str]]] = []

    async def follow_items(
        _actor: object, household_id: str, ids: Sequence[str]
    ) -> None:
        items.append((household_id, list(ids)))

    recipe_follow.register_items(follow_items)
    await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, ["b", None, "a", "b", ""])
    await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, [None])
    assert items == [(HOUSEHOLD, ["b", "a"])]
    assert seen == [["b", "a"]]


async def test_nothing_installed_for_the_food_items_leaves_the_recipes_following(
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen = _record_follows()
    recipe_follow.register_items(None)
    with caplog.at_level(logging.ERROR):
        await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, ["a"])
    assert (seen, caplog.records) == ([["a"]], [])


async def test_the_food_items_follow_runs_when_no_recipes_follow_is_installed() -> None:
    items: list[list[str]] = []

    async def follow_items(_actor: object, _household: str, ids: Sequence[str]) -> None:
        items.append(list(ids))

    recipe_follow.register(None)
    recipe_follow.register_items(follow_items)
    await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, ["a"])
    assert items == [["a"]]


async def test_a_failure_following_the_food_items_is_logged_and_the_recipes_still_follow(
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen = _record_follows()

    async def follow_items(
        _actor: object, _household: str, _ids: Sequence[str]
    ) -> None:
        raise RuntimeError("the meals are down")

    recipe_follow.register_items(follow_items)
    with caplog.at_level(logging.ERROR):
        await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, ["a"])
    assert "food items did not follow the write of foods ['a']" in caplog.text
    assert seen == [["a"]]


async def test_a_failure_following_the_recipes_is_logged_and_the_food_items_still_follow(
    caplog: pytest.LogCaptureFixture,
) -> None:
    items: list[list[str]] = []

    async def follow(_actor: object, _household: str, _ids: Sequence[str]) -> None:
        raise RuntimeError("the recipes are down")

    async def follow_items(_actor: object, _household: str, ids: Sequence[str]) -> None:
        items.append(list(ids))

    recipe_follow.register(follow)
    recipe_follow.register_items(follow_items)
    with caplog.at_level(logging.ERROR):
        await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, ["a"])
    assert "recipes did not follow the write of foods ['a']" in caplog.text
    assert items == [["a"]]


def test_the_recipes_domain_installs_the_food_item_follow_at_import() -> None:
    installed = recipe_follow._follow_items  # pyright: ignore[reportPrivateUsage]
    assert installed is nutrition_service.resnapshot_food_items_after_write


# ---- the plain foods whose stored fallback a write changed ----------------------


def _record_follows() -> list[list[str]]:
    seen: list[list[str]] = []

    async def follow(_actor: object, _household: str, ids: Sequence[str]) -> None:
        seen.append(list(ids))

    recipe_follow.register(follow)
    return seen


async def test_the_plain_foods_a_request_changed_are_named_by_its_next_write() -> None:
    seen = _record_follows()
    recipe_follow.note_fallbacks_changed(HOUSEHOLD, ["plain", "other"])
    recipe_follow.note_fallbacks_changed(HOUSEHOLD, ["plain"])
    recipe_follow.note_fallbacks_changed("another household", ["theirs"])
    recipe_follow.note_fallbacks_changed(HOUSEHOLD, [])
    await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, ["product", "plain"])
    assert seen == [["product", "plain", "other"]]
    # said once: the note is taken by the write that names it
    await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, ["product"])
    assert seen == [["product", "plain", "other"], ["product"]]
    # and only to its own household
    await recipe_follow.after_food_write(ACTOR, "another household", [])
    assert seen[-1] == ["theirs"]


async def test_a_write_naming_nothing_still_tells_the_recipes_what_was_noted() -> None:
    seen = _record_follows()
    recipe_follow.note_fallbacks_changed(HOUSEHOLD, ["plain"])
    await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, [])
    assert seen == [["plain"]]
    await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, [])
    assert seen == [["plain"]]


async def test_another_request_does_not_see_the_note_of_this_one() -> None:
    seen = _record_follows()

    async def request() -> None:
        recipe_follow.note_fallbacks_changed(HOUSEHOLD, ["theirs"])
        await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, ["b"])

    recipe_follow.note_fallbacks_changed(HOUSEHOLD, ["mine"])
    # a request of its own starts from an empty context, as the server's tasks do
    await asyncio.create_task(request(), context=contextvars.Context())
    await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, ["a"])
    assert seen == [["b", "theirs"], ["a", "mine"]]


async def test_a_merge_chooses_the_fallbacks_again_and_names_what_changed() -> None:
    seen = _record_follows()
    asked: list[list[str]] = []

    async def refresh(_actor: object, _household: str, ids: Sequence[str]) -> list[str]:
        asked.append(list(ids))
        return ["plain"]

    recipe_follow.register_fallbacks(refresh)
    await recipe_follow.after_food_write(
        ACTOR, HOUSEHOLD, ["keep", None, "drop", "keep"], refresh_fallbacks=True
    )
    assert asked == [["keep", "drop"]]
    assert seen == [["keep", "drop", "plain"]]


async def test_a_write_that_does_not_ask_for_it_chooses_no_fallback_again() -> None:
    seen = _record_follows()
    asked: list[list[str]] = []

    async def refresh(_actor: object, _household: str, ids: Sequence[str]) -> list[str]:
        asked.append(list(ids))
        return ["plain"]

    recipe_follow.register_fallbacks(refresh)
    await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, ["a"])
    await recipe_follow.after_food_write(ACTOR, HOUSEHOLD, [], refresh_fallbacks=True)
    assert asked == []
    assert seen == [["a"]]
    # the same function, asked for with foods to choose for
    await recipe_follow.after_food_write(
        ACTOR, HOUSEHOLD, ["b"], refresh_fallbacks=True
    )
    assert asked == [["b"]]
    assert seen == [["a"], ["b", "plain"]]


async def test_nothing_installed_for_fallbacks_still_tells_the_recipes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen = _record_follows()
    asked: list[list[str]] = []

    async def refresh(_actor: object, _household: str, ids: Sequence[str]) -> list[str]:
        asked.append(list(ids))
        return ["plain"]

    recipe_follow.register_fallbacks(None)
    with caplog.at_level(logging.ERROR):
        await recipe_follow.after_food_write(
            ACTOR, HOUSEHOLD, ["a"], refresh_fallbacks=True
        )
    assert seen == [["a"]]
    assert caplog.text == ""
    # once something is installed, the same write chooses and names what changed
    recipe_follow.register_fallbacks(refresh)
    await recipe_follow.after_food_write(
        ACTOR, HOUSEHOLD, ["a"], refresh_fallbacks=True
    )
    assert asked == [["a"]]
    assert seen == [["a"], ["a", "plain"]]


async def test_a_failure_choosing_fallbacks_again_is_logged_and_the_recipes_still_follow(
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen = _record_follows()

    async def refresh(
        _actor: object, _household: str, _ids: Sequence[str]
    ) -> list[str]:
        raise RuntimeError("the foods are down")

    recipe_follow.register_fallbacks(refresh)
    with caplog.at_level(logging.ERROR):
        await recipe_follow.after_food_write(
            ACTOR, HOUSEHOLD, ["a"], refresh_fallbacks=True
        )
    assert "fallbacks were not chosen again after foods ['a']" in caplog.text
    assert seen == [["a"]]


def test_the_foods_domain_installs_its_fallback_refresh_at_import() -> None:
    from foodable_api.domains.foods import service as foods

    assert recipe_follow._refresh is foods.refresh_after_commit  # pyright: ignore[reportPrivateUsage]
