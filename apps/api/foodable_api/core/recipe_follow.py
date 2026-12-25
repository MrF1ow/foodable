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

The same call carries the food items of meals (``register_items``): a food item on a
meal dated today or later in its owner's zone takes the numbers its food gives now,
the way a recipe's item takes its recipe's, in transactions of their own once the food
write has committed, with a failure logged and never raised. Each of the two follows
runs on its own, so one failing leaves the other done.

A write that changes what recipes make without naming a food (a person's version
put back, a line put back) tells the recipes by their ids (``after_recipe_write``);
the guard's undo uses both once its transaction has committed.

A write that stores a different fallback on a plain food (``refresh_fallback``) changes
the numbers the recipes read from that food too, though the caller named another food
(a product put away, a usual set). It notes the plain foods it changed
(``note_fallbacks_changed``), and the next ``after_food_write`` of the same request
names them as well, once the write has committed. The note lives in the request's
context, so another request never sees it, and a write that rolls back leaves a note
that only makes the recipes look again at foods that did not change (they write only
where a figure differs).

A write that gives a product numbers it lacked (a barcode fill) can make it the pick of
the plain food it is filed under, or change the pick's figures, on a food the write did
not lock: the caller may hold other rows, so the choice is made again once it has
committed, as after a merge. The write notes the product (``note_numbers_changed``) and
the next ``after_food_write`` of the same request chooses the fallback of its plain
food again first; a caller that never calls it leaves the plain food to the next event
that touches it.

A merge, and an undo that brings merged foods back, leave stored fallbacks stale on
foods the write did not lock (the plain food a merged-away product was filed under).
Their callers pass ``refresh_fallbacks=True`` to ``after_food_write``: once the write
has committed, the foods domain's installed function (``register_fallbacks``) chooses
the fallback of those foods again, in a transaction of its own that takes the plain
foods first, and the plain foods it changed are followed with the rest. A failure
there is logged and never reaches the caller, and the next event that touches the
plain food chooses again.
"""

import logging
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar

from foodable_api.core.actor import Actor

logger = logging.getLogger(__name__)

type Follow = Callable[[Actor, str, Sequence[str]], Awaitable[None]]
"""The installed work: the actor, the household and the foods that changed."""

type FollowRecipes = Callable[[Actor, str, Sequence[str]], Awaitable[None]]
"""The installed work for writes that name recipes: the actor, the household and
the recipes whose rows changed."""

type FollowItems = Callable[[Actor, str, Sequence[str]], Awaitable[None]]
"""The installed work for the food items of meals: the actor, the household and the
foods that changed."""

type RefreshFallbacks = Callable[[Actor, str, Sequence[str]], Awaitable[list[str]]]
"""The installed work that chooses fallbacks again: the actor, the household and the
foods a write changed. It returns the ids of the plain foods whose fallback changed."""

_follow: Follow | None = None
_follow_recipes: FollowRecipes | None = None
_follow_items: FollowItems | None = None
_refresh: RefreshFallbacks | None = None

# The plain foods whose stored fallback the request changed, by household, until the
# next ``after_food_write`` names them. Created by the request that notes them.
_noted: ContextVar[dict[str, list[str]] | None] = ContextVar(
    "recipe_follow_noted_fallbacks", default=None
)


# The foods whose own numbers a write filled in this request, by household, until the
# next ``after_food_write`` chooses their plain foods' fallbacks again.
_numbers: ContextVar[dict[str, list[str]] | None] = ContextVar(
    "recipe_follow_noted_numbers", default=None
)


def register(follow: Follow | None) -> None:
    """Install the function a food write calls after it commits (``None`` removes it)."""
    global _follow
    _follow = follow


def register_recipes(follow: FollowRecipes | None) -> None:
    """Install the function a write that names recipes calls after it commits."""
    global _follow_recipes
    _follow_recipes = follow


def register_items(follow: FollowItems | None) -> None:
    """Install the function that re-snapshots the food items of meals once a food
    write has committed (``None`` removes it)."""
    global _follow_items
    _follow_items = follow


def register_fallbacks(refresh: RefreshFallbacks | None) -> None:
    """Install the function that chooses fallbacks again once a merge or an undo has
    committed (``None`` removes it)."""
    global _refresh
    _refresh = refresh


def note_fallbacks_changed(household_id: str, food_ids: Sequence[str]) -> None:
    """Remember that the stored fallback of these plain foods changed in this request,
    for the next ``after_food_write`` to name (see the module's text)."""
    if not food_ids:
        return
    noted = _noted.get()
    if noted is None:
        noted = dict[str, list[str]]()
        _noted.set(noted)
    held = noted.setdefault(household_id, [])
    held.extend(f for f in food_ids if f not in held)


def note_numbers_changed(household_id: str, food_ids: Sequence[str]) -> None:
    """Remember that a write gave these foods numbers, for the next
    ``after_food_write`` to choose the fallback of the plain foods they are filed under
    again (see the module's text)."""
    if not food_ids:
        return
    noted = _numbers.get()
    if noted is None:
        noted = dict[str, list[str]]()
        _numbers.set(noted)
    held = noted.setdefault(household_id, [])
    held.extend(f for f in food_ids if f not in held)


def _take_numbers(household_id: str) -> list[str]:
    noted = _numbers.get()
    return [] if noted is None else noted.pop(household_id, [])


def _take_noted(household_id: str) -> list[str]:
    noted = _noted.get()
    return [] if noted is None else noted.pop(household_id, [])


async def after_food_write(
    actor: Actor,
    household_id: str,
    food_ids: Sequence[str | None],
    *,
    refresh_fallbacks: bool = False,
) -> None:
    """Tell the recipes these foods changed, and the plain foods the request stored a
    different fallback on (``note_fallbacks_changed``). Call it after the write's
    transaction has committed; a food a product of which changed is named by the
    product or by its plain food, and a food that stopped being a product by both.

    ``refresh_fallbacks`` is for a write that can leave a stored fallback stale on a
    food it did not lock (a merge, an undo that brings foods back): the fallbacks of
    these foods, and of every plain food that names one of them as its fallback
    product, are chosen again first (see the module's text)."""
    named = [f for f in dict.fromkeys(food_ids) if f]
    filled = _take_numbers(household_id)
    again = [*named] if refresh_fallbacks else []
    again.extend(i for i in filled if i not in again)
    if again and _refresh is not None:
        try:
            note_fallbacks_changed(
                household_id, await _refresh(actor, household_id, again)
            )
        except Exception:
            logger.exception("fallbacks were not chosen again after foods %s", again)
    ids = list(dict.fromkeys(f for f in (*named, *_take_noted(household_id)) if f))
    if not ids:
        return
    if _follow is not None:
        try:
            await _follow(actor, household_id, ids)
        except Exception:
            logger.exception("recipes did not follow the write of foods %s", ids)
    if _follow_items is not None:
        try:
            await _follow_items(actor, household_id, ids)
        except Exception:
            logger.exception("food items did not follow the write of foods %s", ids)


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
