"""``/api/v1/agent``: Settings > AI connections' Recent changes and Undo. Any
member reads the household's changes; only the owner and the member an agent acted
as may undo one, for 24 hours, and not once its rows changed since."""

from fastapi import APIRouter, Depends

from foodable_api.core.auth.viewer import Viewer, member_viewer
from foodable_api.core.errors import ApiError, Code, problem_responses
from foodable_api.domains.agent import service
from foodable_api.domains.agent.schemas import AgentAction, AgentActionList, Undone

router = APIRouter(prefix="/api/v1/agent", tags=["agent"])

_ERRORS = (Code.unauthenticated, Code.no_household)


def _household(found: Viewer) -> str:
    if found.household_id is None:  # member_viewer lets no such viewer through
        raise ApiError(Code.no_household)
    return found.household_id


@router.get(
    "/actions",
    operation_id="agent_list_actions",
    summary="The household's recent agent changes, newest first",
    responses=problem_responses(*_ERRORS),
)
async def list_actions(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> AgentActionList:
    _household(found)
    rows = await service.activity(found.actor, found.role)
    return AgentActionList(actions=[AgentAction.model_validate(r) for r in rows])


@router.post(
    "/actions/{action_id}/undo",
    operation_id="agent_undo_action",
    summary="Put one agent change back, within its 24 hours",
    responses=problem_responses(
        *_ERRORS, Code.invalid_input, Code.not_found, Code.conflict
    ),
)
async def undo_action(
    action_id: str,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Undone:
    message = await service.undo(_household(found), found.user_id, action_id)
    return Undone(status="undone", message=message)
