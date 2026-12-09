"""``/api/v1/settings``: the signed-in person's notification settings
(Settings > Notifications)."""

from fastapi import APIRouter, Depends

from foodable_api.core.auth.viewer import Viewer, member_viewer
from foodable_api.core.errors import ApiError, Code, problem_responses
from foodable_api.domains.settings import service
from foodable_api.domains.settings.schemas import (
    Kind,
    NotificationSetting,
    NotificationSettings,
    NotificationSettingUpdate,
)

router = APIRouter(prefix="/api/v1/settings", tags=["settings"])

_ERRORS = (Code.unauthenticated, Code.no_household)


def _household(found: Viewer) -> str:
    if found.household_id is None:  # member_viewer lets no such viewer through
        raise ApiError(Code.no_household)
    return found.household_id


@router.get(
    "/notification-settings",
    operation_id="settings_list_notification_settings",
    summary="Which kinds of notification the signed-in person gets",
    responses=problem_responses(*_ERRORS),
)
async def list_notification_settings(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> NotificationSettings:
    settings = await service.settings_for(found.actor, _household(found), found.user_id)
    return NotificationSettings(settings=settings)


@router.put(
    "/notification-settings/{kind}",
    operation_id="settings_update_notification_setting",
    summary="Turn one kind of notification on or off for the signed-in person",
    responses=problem_responses(*_ERRORS, Code.invalid_input, Code.forbidden),
)
async def update_notification_setting(
    kind: Kind,
    body: NotificationSettingUpdate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> NotificationSetting:
    return await service.set_setting(
        found.actor,
        _household(found),
        (found.user_id, found.role or "member"),
        kind,
        body.enabled,
    )
