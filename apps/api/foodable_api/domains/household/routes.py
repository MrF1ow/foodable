"""``/api/v1/household``: Settings > Household, the Account name and picture, and AI
connections; and ``POST /api/v1/household`` for a signed-in person with no household
(Q68).

Each route's permission is ``core/permissions.can`` (``require_action``); a route that
names another member re-checks that they are in the viewer's household. The person a
self route acts on is always the session's, never the request's.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response

from foodable_api.core.auth import accounts
from foodable_api.core.auth.viewer import Viewer, member_viewer, require_action, viewer
from foodable_api.core.config import Settings
from foodable_api.core.errors import ApiError, Code, problem_responses
from foodable_api.core.permissions import can
from foodable_api.domains.household import service
from foodable_api.domains.household.schemas import (
    AgentPermissions,
    AgentPermissionsUpdate,
    AiConnection,
    AiConnectionList,
    AvatarSaved,
    HouseholdCreate,
    HouseholdCreated,
    HouseholdSettings,
    HouseholdSettingsUpdate,
    Invite,
    InviteCreated,
    InviteList,
    MemberCreate,
    MemberCreated,
    MemberDetail,
    MemberDirectory,
    MemberSelfUpdate,
    RoleUpdate,
    SocialReader,
    SocialReaderUpdate,
    TokenRotated,
)

router = APIRouter(prefix="/api/v1/household", tags=["household"])

_ERRORS = (Code.unauthenticated, Code.no_household)
_DENIED = (*_ERRORS, Code.forbidden)
_MANAGER = require_action("household.manage")
_MEMBERS = require_action("member.manage")
_NO_STORE = {"Cache-Control": "no-store"}
CONFIRM_READERS = "Confirm you understand the terms before turning this on."


def _household(found: Viewer) -> str:
    if found.household_id is None:  # member_viewer lets no such viewer through
        raise ApiError(Code.no_household)
    return found.household_id


@router.post(
    "",
    operation_id="household_create_household",
    summary="Start a household as a signed-in person who has none",
    status_code=201,
    responses=problem_responses(
        Code.unauthenticated,
        Code.invalid_input,
        Code.already_in_household,
        Code.household_exists,
    ),
)
async def create_household(
    body: HouseholdCreate,
    request: Request,
    found: Viewer = Depends(viewer),  # noqa: B008
) -> HouseholdCreated:
    settings: Settings = request.app.state.settings
    policy = accounts.parse_signup_policy(settings.signup_policy)
    created = await service.create_household(
        found.user_id, body.household_name, body.display_name, policy
    )
    return HouseholdCreated(household_id=created)


# ---- the household's settings


async def _settings(found: Viewer) -> HouseholdSettings:
    household_id = _household(found)
    config = await service.config_wire(found.actor, household_id)
    place = await service.location(found.actor, household_id)
    defaulted = await service.timezone_defaulted(
        found.actor, household_id, config["timezone"]
    )
    added = await service.restock_last_run_added(found.actor, household_id)
    return HouseholdSettings.model_validate(
        {
            **config,
            "location": place,
            "timezone_defaulted": defaulted,
            "restock_last_run_added": added,
        }
    )


@router.get(
    "/settings",
    operation_id="household_get_settings",
    summary="The household's name, places, preferences, restock and location",
    responses=problem_responses(*_ERRORS),
)
async def get_settings(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> HouseholdSettings:
    return await _settings(found)


@router.patch(
    "/settings",
    operation_id="household_update_settings",
    summary="Change the household's settings (owner or admin)",
    responses=problem_responses(*_DENIED, Code.invalid_input),
)
async def update_settings(
    body: HouseholdSettingsUpdate,
    found: Viewer = _MANAGER,
) -> HouseholdSettings:
    household_id = _household(found)
    sent = body.model_dump(exclude_unset=True)
    moves = "location" in sent
    place = sent.pop("location", None)
    patch = service.parse_config_patch(sent)
    await service.update_config(found.actor, household_id, patch)
    if moves:
        await service.set_location(found.actor, household_id, place or "")
    return await _settings(found)


@router.put(
    "/social-readers/{reader}",
    operation_id="household_set_social_readers",
    summary="Let recipe links from TikTok or Facebook be read (owner)",
    responses=problem_responses(*_DENIED, Code.invalid_input),
)
async def set_social_reader(
    reader: SocialReader,
    body: SocialReaderUpdate,
    found: Viewer = require_action("household.recipe_link_readers"),  # noqa: B008
) -> HouseholdSettings:
    if body.enabled and not body.confirm:
        raise ApiError(Code.invalid_input, CONFIRM_READERS)
    await service.set_social_reader(
        found.actor, _household(found), reader, body.enabled
    )
    return await _settings(found)


# ---- members


@router.get(
    "/members",
    operation_id="household_list_members",
    summary="The household's members, with when each was last seen",
    responses=problem_responses(*_ERRORS),
)
async def list_members(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> MemberDirectory:
    members = await service.member_directory(found.actor, _household(found))
    return MemberDirectory.model_validate({"members": members})


@router.post(
    "/members",
    operation_id="household_create_member",
    summary="Add a person with their own login (owner or admin; a role: owner only)",
    status_code=201,
    responses=problem_responses(
        *_DENIED, Code.invalid_input, Code.email_taken, Code.conflict
    ),
)
async def create_member(
    body: MemberCreate,
    found: Viewer = _MANAGER,
) -> MemberCreated:
    # Only the owner chooses a role, so a forged body cannot make an admin.
    if (
        body.role is not None
        and not can(found.user_id, found.role, "household.owner_only").ok
    ):
        raise ApiError(Code.forbidden, service.ROLE_OWNER_ONLY)
    role = "member" if body.role is None else service.chosen_role(body.role)
    draft = service.parse_member_input(body.display_name, body.login, body.password)
    user_id = await service.add_member(_household(found), draft, role)
    return MemberCreated(user_id=user_id, role=role)


@router.patch(
    "/members/me",
    operation_id="household_update_own_member",
    summary="Change the signed-in member's own name",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def update_own_member(
    body: MemberSelfUpdate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> MemberDetail:
    household_id = _household(found)
    if body.display_name is not None:
        await service.update_display_name(
            household_id, found.user_id, body.display_name
        )
    return await _member_detail(found, found.user_id)


async def _member_detail(found: Viewer, user_id: str) -> MemberDetail:
    members = await service.member_directory(found.actor, _household(found))
    row = next((m for m in members if m["user_id"] == user_id.lower()), None)
    if row is None:
        raise ApiError(Code.not_found, service.NOT_IN_HOUSEHOLD)
    return MemberDetail.model_validate(row)


@router.get(
    "/members/{user_id}",
    operation_id="household_get_member",
    summary="One member of the household",
    responses=problem_responses(*_ERRORS, Code.invalid_input, Code.not_found),
)
async def get_member(
    user_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> MemberDetail:
    return await _member_detail(found, str(user_id))


async def _target(found: Viewer, user_id: UUID, action: str) -> dict[str, object]:
    target = await service.member_of(found.actor, _household(found), str(user_id))
    return service.managed_target(found.user_id, found.role, target, action)


@router.put(
    "/members/{user_id}/role",
    operation_id="household_set_member_role",
    summary="Make a member an admin, or an admin a member (owner)",
    responses=problem_responses(
        *_DENIED, Code.invalid_input, Code.not_found, Code.conflict
    ),
)
async def set_member_role(
    user_id: UUID,
    body: RoleUpdate,
    found: Viewer = require_action("member.change_role"),  # noqa: B008
) -> MemberDetail:
    target = await _target(found, user_id, "member.change_role")
    role = service.chosen_role(body.role)
    await service.set_role(_household(found), str(target["user_id"]), role)
    return await _member_detail(found, str(target["user_id"]))


@router.post(
    "/members/{user_id}/make-owner",
    operation_id="household_make_member_owner",
    summary="Hand ownership to a member; the old owner stays on as an admin (owner)",
    responses=problem_responses(
        *_DENIED, Code.invalid_input, Code.not_found, Code.conflict
    ),
)
async def make_owner(
    user_id: UUID,
    found: Viewer = require_action("member.transfer_ownership"),  # noqa: B008
) -> MemberDirectory:
    target = await _target(found, user_id, "member.transfer_ownership")
    household_id = _household(found)
    await service.transfer_ownership(
        household_id, found.user_id, str(target["user_id"])
    )
    members = await service.member_directory(found.actor, household_id)
    return MemberDirectory.model_validate({"members": members})


@router.delete(
    "/members/{user_id}",
    operation_id="household_delete_member",
    summary="Remove a person: their login and own data go, shared data stays (owner)",
    status_code=204,
    responses=problem_responses(
        *_DENIED, Code.invalid_input, Code.not_found, Code.conflict
    ),
)
async def delete_member(
    user_id: UUID,
    confirm: Annotated[bool, Query(description="Must be true: removing is final.")],
    found: Viewer = require_action("member.remove"),  # noqa: B008
) -> Response:
    target = await _target(found, user_id, "member.remove")
    if not confirm:
        raise ApiError(
            Code.invalid_input,
            f"Confirm removing {target['display_name']} in the sheet.",
        )
    await service.remove_member(_household(found), str(target["user_id"]))
    return Response(status_code=204)


# ---- invites


@router.get(
    "/invites",
    operation_id="household_list_invites",
    summary="The household's invites, newest first (owner)",
    responses=problem_responses(*_DENIED),
)
async def list_invites(found: Viewer = _MEMBERS) -> InviteList:
    invites = await service.list_invites(found.actor, _household(found))
    return InviteList.model_validate({"invites": invites})


@router.post(
    "/invites",
    operation_id="household_create_invite",
    summary="A new invite; its code is shown once (owner)",
    status_code=201,
    responses=problem_responses(*_DENIED),
)
async def create_invite(response: Response, found: Viewer = _MEMBERS) -> InviteCreated:
    invite, code = await service.create_invite(
        found.actor, _household(found), found.user_id
    )
    response.headers.update(_NO_STORE)
    return InviteCreated(invite=Invite.model_validate(invite), code=code)


@router.delete(
    "/invites/{invite_id}",
    operation_id="household_delete_invite",
    summary="Revoke an unused invite; one already gone or used is no error (owner)",
    status_code=204,
    responses=problem_responses(*_DENIED, Code.invalid_input),
)
async def delete_invite(invite_id: UUID, found: Viewer = _MEMBERS) -> Response:
    # As TS's revoke route: whether an unused invite was found is not reported, so a
    # second "Revoke" succeeds. A used invite stays (it records who joined).
    await service.revoke_invite(found.actor, _household(found), str(invite_id))
    return Response(status_code=204)


# ---- the household's bot token


@router.post(
    "/tokens",
    operation_id="household_rotate_tokens",
    summary="A new household bot token, replacing the old one; shown once (owner)",
    status_code=201,
    responses=problem_responses(*_DENIED),
)
async def rotate_token(
    response: Response,
    found: Viewer = require_action("household.rotate_token"),  # noqa: B008
) -> TokenRotated:
    token, issued_at = await service.rotate_token(_household(found), found.user_id)
    # The token is in this answer and nowhere else: never cached.
    response.headers.update(_NO_STORE)
    return TokenRotated(token=token, issued_at=issued_at)


# ---- member pictures

_AVATAR_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "private, max-age=31536000, immutable",
    "Content-Disposition": "inline",
    "Content-Security-Policy": "default-src 'none'; sandbox",
}


@router.get(
    "/avatars/{user_id}",
    operation_id="household_get_avatar",
    summary="A member's picture, to the members of their household",
    response_class=Response,
    responses={
        200: {
            "content": {
                "image/jpeg": {},
                "image/png": {},
                "image/webp": {},
            },
            "description": "The picture",
        },
        304: {"description": "The picture has not changed (If-None-Match)"},
        **problem_responses(*_ERRORS, Code.invalid_input, Code.not_found),
    },
)
async def get_avatar(
    user_id: str,
    found: Viewer = Depends(member_viewer),  # noqa: B008
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    # The same 404 for anyone else and any id without a picture: the answer does not
    # say who exists. The bytes were checked by magic number, but only the header,
    # so the answer carries its own policy that never lets it render as a document.
    picture = await service.avatar(found.actor, _household(found), user_id)
    if picture is None:
        raise ApiError(Code.not_found)
    data = bytes(picture["bytes"])
    etag = service.avatar_etag(data)
    headers = {**_AVATAR_HEADERS, "ETag": etag}
    if if_none_match == etag:
        return Response(
            status_code=304,
            headers={**headers, "Content-Type": picture["content_type"]},
        )
    return Response(content=data, media_type=picture["content_type"], headers=headers)


@router.put(
    "/avatars/me",
    operation_id="household_set_own_avatars",
    summary="Set the signed-in member's picture (the raw JPEG, PNG or WebP bytes)",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "image/jpeg": {"schema": {"type": "string", "format": "binary"}},
                "image/png": {"schema": {"type": "string", "format": "binary"}},
                "image/webp": {"schema": {"type": "string", "format": "binary"}},
            },
        }
    },
    responses=problem_responses(*_ERRORS, Code.invalid_input, Code.payload_too_large),
)
async def set_own_avatar(
    request: Request,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> AvatarSaved:
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > service.AVATAR_UPLOAD_LIMIT:
            raise ApiError(Code.payload_too_large, service.AVATAR_TOO_LARGE)
    saved = await service.set_avatar(
        found.actor, _household(found), found.user_id, bytes(data)
    )
    return AvatarSaved.model_validate(saved)


@router.delete(
    "/avatars/me",
    operation_id="household_delete_own_avatars",
    summary="Remove the signed-in member's picture",
    status_code=204,
    responses=problem_responses(*_ERRORS),
)
async def delete_own_avatar(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Response:
    await service.delete_avatar(found.actor, _household(found), found.user_id)
    return Response(status_code=204)


# ---- AI connections and the agents' delete switches


@router.get(
    "/ai-connections",
    operation_id="household_list_ai_connections",
    summary="The AI apps the signed-in member has connected",
    responses=problem_responses(*_ERRORS),
)
async def list_ai_connections(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> AiConnectionList:
    rows = await service.connections(found.user_id)
    return AiConnectionList(connections=[AiConnection.model_validate(r) for r in rows])


@router.delete(
    "/ai-connections/{client_id}",
    operation_id="household_delete_ai_connections",
    summary="Disconnect one of the signed-in member's apps ('unknown': no recorded app)",
    status_code=204,
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def delete_ai_connection(
    client_id: str,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Response:
    # Always the caller's own tokens: the person comes from the session.
    await service.revoke_connection(found.user_id, client_id)
    return Response(status_code=204)


@router.get(
    "/agent-permissions",
    operation_id="household_get_agent_permissions",
    summary="Whether agents may delete: the household's switch and the member's own",
    responses=problem_responses(*_ERRORS),
)
async def get_agent_permissions(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> AgentPermissions:
    return AgentPermissions.model_validate(
        await service.agent_permissions(found.actor, _household(found), found.user_id)
    )


@router.put(
    "/agent-permissions",
    operation_id="household_set_agent_permissions",
    summary="Set the household's switch (owner) or the member's own switch",
    responses=problem_responses(*_DENIED, Code.invalid_input, Code.conflict),
)
async def set_agent_permissions(
    body: AgentPermissionsUpdate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> AgentPermissions:
    household_id = _household(found)
    if body.household_allowed is not None:
        allowed = can(found.user_id, found.role, "agents.household_switch")
        if not allowed.ok:
            raise ApiError(Code.forbidden, getattr(allowed, "reason", None))
        await service.set_household_switch(
            found.actor, household_id, body.household_allowed
        )
    if body.member_allowed is not None:
        await service.set_member_switch(
            found.actor, household_id, found.user_id, found.role, body.member_allowed
        )
    return AgentPermissions.model_validate(
        await service.agent_permissions(found.actor, household_id, found.user_id)
    )
