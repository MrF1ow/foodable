"""``/api/v1/profile``: the signed-in person's own settings (Settings > Timezone,
Units, Nutrients, Display, and the widgets switch of AI connections)."""

from typing import Any

from fastapi import APIRouter, Depends

from foodable_api.core.auth.viewer import Viewer, viewer
from foodable_api.core.errors import Code, problem_responses
from foodable_api.domains.profile import service
from foodable_api.domains.profile.schemas import ProfileOut, ProfileUpdate

router = APIRouter(prefix="/api/v1/profile", tags=["profile"])

_ERRORS = (Code.unauthenticated,)


@router.get(
    "/profiles/me",
    operation_id="profile_get_profile",
    summary="The signed-in person's settings",
    responses=problem_responses(*_ERRORS),
)
async def get_profile(found: Viewer = Depends(viewer)) -> ProfileOut:  # noqa: B008
    profile = await service.get_profile(found.actor, found.user_id)
    return ProfileOut.model_validate(service.profile_out(found.user_id, profile))


@router.patch(
    "/profiles/me",
    operation_id="profile_update_profile",
    summary="Change some of the signed-in person's settings",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def update_profile(
    body: ProfileUpdate,
    found: Viewer = Depends(viewer),  # noqa: B008
) -> ProfileOut:
    patch: dict[str, Any] = {
        name: getattr(body, name) for name in sorted(body.model_fields_set)
    }
    saved = await service.update_settings(found.actor, found.user_id, patch)
    return ProfileOut.model_validate(service.profile_out(found.user_id, saved))
