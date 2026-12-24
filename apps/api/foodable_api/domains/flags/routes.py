"""``/api/v1/flags``: Settings > Flags (owner only; admin, so no MCP twin)."""

from fastapi import APIRouter, Depends

from foodable_api.core.auth.viewer import Viewer, viewer
from foodable_api.core.errors import Code, problem_responses
from foodable_api.domains.flags import service
from foodable_api.domains.flags.schemas import FlagList, FlagState, FlagUpdate

router = APIRouter(prefix="/api/v1/flags", tags=["flags"])

_ERRORS = (Code.unauthenticated, Code.no_household, Code.forbidden)


@router.get(
    "",
    operation_id="flags_list_flags",
    summary="Every flag with its value for the household",
    responses=problem_responses(*_ERRORS),
)
async def list_flags(found: Viewer = Depends(viewer)) -> FlagList:  # noqa: B008
    return await service.list_flags(found)


@router.put(
    "/{name}",
    operation_id="flags_set_flag",
    summary="Switch one flag for the household",
    responses=problem_responses(
        *_ERRORS,
        Code.unknown_flag,
        Code.invalid_input,
        Code.foods_without_numbers,
        Code.numbers_not_ready,
    ),
)
async def set_flag(
    name: str,
    body: FlagUpdate,
    found: Viewer = Depends(viewer),  # noqa: B008
) -> FlagState:
    return await service.set_flag(found, name, body.value)
