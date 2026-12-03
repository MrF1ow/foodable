"""``/api/v1/goals``: the signed-in person's standing daily goals (Settings >
Goals) and the goals that apply on a day."""

from typing import Any

from fastapi import APIRouter, Depends

from foodable_api.core.auth.viewer import Viewer, member_viewer
from foodable_api.core.errors import Code, problem_responses
from foodable_api.domains.goals import service
from foodable_api.domains.goals.schemas import Goals, GoalsUpdate, GoalsView
from foodable_api.domains.profile import service as profile

router = APIRouter(prefix="/api/v1/goals", tags=["goals"])

_ERRORS = (Code.unauthenticated, Code.no_household)
_GOAL_FIELDS = tuple(Goals.model_fields)


def _goals(row: dict[str, Any] | None) -> Goals | None:
    if row is None:
        return None
    return Goals.model_validate({f: row.get(f) for f in _GOAL_FIELDS})


async def _view(found: Viewer, date: str | None) -> GoalsView:
    tz = await profile.user_timezone(found.actor, found.user_id)
    day = date or profile.today_in_tz(tz)
    standing = await service.get_goals(found.actor, found.user_id)
    for_date = await service.goals_for_date(found.actor, found.user_id, day)
    return GoalsView(goals=_goals(standing), date=day, for_date=_goals(for_date))


@router.get(
    "/daily-goals/me",
    operation_id="goals_get_daily_goals",
    summary="The signed-in person's standing goals and those of a day (today)",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def get_daily_goals(
    date: str | None = None,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> GoalsView:
    return await _view(found, date)


@router.patch(
    "/daily-goals/me",
    operation_id="goals_update_daily_goals",
    summary="Change the signed-in person's standing goals",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def update_daily_goals(
    body: GoalsUpdate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> GoalsView:
    fields = {f: getattr(body, f) for f in body.model_fields_set}
    if fields:
        await service.update_standing_goals(found.actor, found.user_id, fields)
    return await _view(found, None)
