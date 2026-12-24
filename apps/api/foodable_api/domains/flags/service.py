"""Reading and switching flags: the owner's (``flags.manage``), in their household."""

from collections.abc import Sequence
from typing import Any

from foodable_api.core.actor import SystemActor
from foodable_api.core.auth.viewer import Viewer
from foodable_api.core.db import run
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.flags import (
    CACHE,
    FLAGS,
    Flag,
    environment_value,
    require_flag,
)
from foodable_api.core.permissions import can
from foodable_api.domains.flags import repository
from foodable_api.domains.flags.schemas import FlagList, FlagState
from foodable_api.domains.foods import service as foods

# The foods a refusal names; the count is of all of them.
NAMES_SHOWN = 20


def _check(viewer: Viewer) -> str:
    if viewer.household_id is None:
        raise ApiError(Code.no_household)
    allowed = can(viewer.user_id, viewer.role, "flags.manage")
    if not allowed.ok:
        raise ApiError(Code.forbidden, getattr(allowed, "reason", None))
    return viewer.household_id


def _state(
    viewer: Viewer, name: str, flag: Flag, row: dict[str, Any] | None
) -> FlagState:
    stored = row["value"] if row else None
    overlaid = environment_value(name, viewer.household_id, viewer.role)
    if overlaid is not None:
        value = overlaid
    else:
        value = stored if isinstance(stored, bool) else flag.fallback
    return FlagState(
        name=name,
        scopes=sorted(flag.scopes),
        kind=flag.kind,
        unit=flag.unit,
        why=flag.why,
        fallback=flag.fallback,
        value=value,
        is_set=isinstance(stored, bool),
        set_by_environment=overlaid is not None,
        updated_at=row["updated_at"] if row else None,
        updated_by=str(row["updated_by"]) if row and row["updated_by"] else None,
    )


async def list_flags(viewer: Viewer) -> FlagList:
    household_id = _check(viewer)
    async with run(viewer.actor) as tx:
        rows = await repository.list_values(tx, household_id)
    return FlagList(
        flags=[
            _state(viewer, name, flag, rows.get(name)) for name, flag in FLAGS.items()
        ]
    )


def _missing_numbers(left: Sequence[foods.Food]) -> tuple[str, list[str]]:
    """The sentence both refusals open with, and the names it lists: how many foods
    lack numbers and the first ``NAMES_SHOWN`` by name."""
    names = [food.name for food in left[:NAMES_SHOWN]]
    count = len(left)
    shown = ", ".join(names)
    if count > len(names):
        shown += f" and {count - len(names)} more"
    lacking = "1 food is" if count == 1 else f"{count} foods are"
    return f"{lacking} missing calories, protein, carbs or fat: {shown}.", names


async def _refusal(left: Sequence[foods.Food]) -> ApiError:
    """Why ``strict-macros`` cannot go on while ``left`` have no numbers. Both
    answers carry ``count`` and ``names``. Before the match of foods to ingredients
    has run it is ``numbers_not_ready``: the match may fill in plain foods, never
    products, so the text says that and also says to give each its numbers, which is
    the only way where the match never runs or the foods listed are products. After
    it, these are what is left (``foods_without_numbers``). The sync's column is read
    as the system in a run of its own, after the viewer's has ended, so no
    connection of one pool is held while a connection of the other is asked for."""
    async with run(SystemActor()) as tx:
        assigned = await repository.concepts_assigned_at(tx)
    missing, names = _missing_numbers(left)
    if assigned is None:
        return ApiError(
            Code.numbers_not_ready,
            f"{missing} Foods have not been matched to their ingredients yet. The "
            "match may fill in plain foods but never products: wait for it, or give "
            "each its numbers in Saved foods or archive it (a product only that "
            "way), then switch this on again.",
            count=len(left),
            names=names,
        )
    return ApiError(
        Code.foods_without_numbers,
        f"{missing} Give each its numbers in Saved foods, or archive it, then switch "
        "this on again.",
        count=len(left),
        names=names,
    )


async def set_flag(viewer: Viewer, name: str, value: bool) -> FlagState:
    household_id = _check(viewer)
    flag = require_flag(name)
    # Switching ``strict-macros`` on, also when it is on already, checks the foods
    # again; anything else stores what it always stored.
    guarded = name == foods.STRICT_MACROS and value
    left: list[foods.Food] = []
    rows: dict[str, dict[str, Any]] = {}
    async with run(viewer.actor) as tx:
        if guarded:
            left = await foods.foods_without_numbers(foods.store_of(tx), household_id)
        if not left:
            await repository.upsert_value(tx, household_id, name, value, viewer.user_id)
            rows = await repository.list_values(tx, household_id)
    if left:
        raise await _refusal(left)
    CACHE.invalidate(household_id)
    return _state(viewer, name, flag, rows.get(name))
