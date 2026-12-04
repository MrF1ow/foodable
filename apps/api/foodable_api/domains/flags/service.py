"""Reading and switching flags: the owner's (``flags.manage``), in their household."""

from typing import Any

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


async def set_flag(viewer: Viewer, name: str, value: bool) -> FlagState:
    household_id = _check(viewer)
    flag = require_flag(name)
    async with run(viewer.actor) as tx:
        await repository.upsert_value(tx, household_id, name, value, viewer.user_id)
        rows = await repository.list_values(tx, household_id)
    CACHE.invalidate(household_id)
    return _state(viewer, name, flag, rows.get(name))
