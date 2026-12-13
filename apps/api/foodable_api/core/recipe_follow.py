"""What a food write tells the recipes: their future meals follow it.

A recipe's meals dated today or later carry the figures the recipe made when they
were written. A change to a food a recipe uses (its nutrition, its unit weights, the
usual product it reads through, a merge of it) changes what the recipe makes, so the
meals follow it. The foods domain cannot import the recipes domain (recipes import
foods), so the recipes domain installs the one function that does the work and the
foods adapters call ``after_food_write`` once their write has committed:

- the food write commits first; the re-snapshot is a separate transaction per
  affected recipe, under that recipe's lock, after it;
- a failure there is logged and never reaches the caller, so the food write stays
  and the next write touching the recipe runs the re-snapshot again;
- with nothing installed (a domain loaded alone) it does nothing.

A write that changes what recipes make without naming a food (a person's version
put back, a line put back) tells the recipes by their ids (``after_recipe_write``);
the guard's undo uses both once its transaction has committed.
"""

import logging
from collections.abc import Awaitable, Callable, Sequence

from foodable_api.core.actor import Actor

logger = logging.getLogger(__name__)

type Follow = Callable[[Actor, str, Sequence[str]], Awaitable[None]]
"""The installed work: the actor, the household and the foods that changed."""

type FollowRecipes = Callable[[Actor, str, Sequence[str]], Awaitable[None]]
"""The installed work for writes that name recipes: the actor, the household and
the recipes whose rows changed."""

_follow: Follow | None = None
_follow_recipes: FollowRecipes | None = None


def register(follow: Follow | None) -> None:
    """Install the function a food write calls after it commits (``None`` removes it)."""
    global _follow
    _follow = follow


def register_recipes(follow: FollowRecipes | None) -> None:
    """Install the function a write that names recipes calls after it commits."""
    global _follow_recipes
    _follow_recipes = follow


async def after_food_write(
    actor: Actor, household_id: str, food_ids: Sequence[str | None]
) -> None:
    """Tell the recipes these foods changed. Call it after the write's transaction
    has committed; a food a product of which changed is named by the product or by
    its plain food, and a food that stopped being a product by both."""
    ids = list(dict.fromkeys(f for f in food_ids if f))
    if not ids or _follow is None:
        return
    try:
        await _follow(actor, household_id, ids)
    except Exception:
        logger.exception("recipes did not follow the write of foods %s", ids)


async def after_recipe_write(
    actor: Actor, household_id: str, recipe_ids: Sequence[str | None]
) -> None:
    """Tell the recipes these recipes' rows changed (a version or a line put back).
    Call it after the write's transaction has committed; a failure is logged and
    never reaches the caller, as with ``after_food_write``."""
    ids = list(dict.fromkeys(r for r in recipe_ids if r))
    if not ids or _follow_recipes is None:
        return
    try:
        await _follow_recipes(actor, household_id, ids)
    except Exception:
        logger.exception("recipes did not follow the write of recipes %s", ids)
