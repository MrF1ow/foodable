"""``/api/v1/views``: one read per web page that would otherwise fan out (I8).

Each view resolves the viewer once (``Depends(viewer)``), embeds ``GET /api/v1/me``'s
answer, and fills the page from the same route functions that serve each resource on
its own, so a view and its parts can never disagree. The parts run concurrently.
"""

import asyncio
from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends

from foodable_api.core.auth.routes import me
from foodable_api.core.auth.viewer import Viewer, viewer
from foodable_api.core.db import MAX_PAGE_LIMIT
from foodable_api.core.errors import Code, problem_responses
from foodable_api.domains.agent import routes as agent
from foodable_api.domains.goals import routes as goals
from foodable_api.domains.household import routes as household
from foodable_api.domains.household.schemas import InviteList
from foodable_api.domains.kitchen import routes as kitchen
from foodable_api.domains.profile import routes as profile
from foodable_api.domains.views.schemas import (
    SettingsAiConnectionsPage,
    SettingsAiConnectionsView,
    SettingsGoalsPage,
    SettingsGoalsView,
    SettingsHouseholdInvitesPage,
    SettingsHouseholdInvitesView,
    SettingsHouseholdPage,
    SettingsHouseholdView,
    SettingsPage,
    SettingsView,
)

router = APIRouter(prefix="/api/v1/views", tags=["views"])

_ERRORS = (Code.unauthenticated,)


async def _count[T](
    list_page: Callable[[str | None], Awaitable[T]],
    rows: Callable[[T], list[object]],
    next_cursor: Callable[[T], str | None],
) -> int:
    """How many rows a paged list holds, over every page."""
    count, cursor = 0, None
    while True:
        page = await list_page(cursor)
        count += len(rows(page))
        cursor = next_cursor(page)
        if cursor is None:
            return count


@router.get(
    "/settings",
    operation_id="views_get_settings",
    summary="Settings home: the viewer and their settings",
    responses=problem_responses(*_ERRORS),
)
async def get_settings(found: Viewer = Depends(viewer)) -> SettingsView:  # noqa: B008
    if found.household_id is None:
        return SettingsView(viewer=await me(found), page=None)
    who, mine = await asyncio.gather(me(found), profile.get_profile(found))
    return SettingsView(viewer=who, page=SettingsPage(profile=mine))


@router.get(
    "/settings/goals",
    operation_id="views_get_settings_goals",
    summary="Settings > Goals: the viewer, their settings, goals and day overrides",
    responses=problem_responses(*_ERRORS),
)
async def get_settings_goals(
    found: Viewer = Depends(viewer),  # noqa: B008
) -> SettingsGoalsView:
    if found.household_id is None:
        return SettingsGoalsView(viewer=await me(found), page=None)
    who, mine, standing, days = await asyncio.gather(
        me(found),
        profile.get_profile(found),
        goals.get_daily_goals(None, found),
        goals.list_goal_days(found),
    )
    return SettingsGoalsView(
        viewer=who,
        page=SettingsGoalsPage(profile=mine, goals=standing, days=days),
    )


@router.get(
    "/settings/ai-connections",
    operation_id="views_get_settings_ai_connections",
    summary="Settings > AI connections: the viewer, their apps, switches and changes",
    responses=problem_responses(*_ERRORS),
)
async def get_settings_ai_connections(
    found: Viewer = Depends(viewer),  # noqa: B008
) -> SettingsAiConnectionsView:
    if found.household_id is None:
        return SettingsAiConnectionsView(viewer=await me(found), page=None)
    who, mine, connections, permissions, actions, members = await asyncio.gather(
        me(found),
        profile.get_profile(found),
        household.list_ai_connections(found),
        household.get_agent_permissions(found),
        agent.list_actions(found),
        household.list_members(found),
    )
    return SettingsAiConnectionsView(
        viewer=who,
        page=SettingsAiConnectionsPage(
            profile=mine,
            connections=connections,
            permissions=permissions,
            actions=actions,
            members=members,
        ),
    )


@router.get(
    "/settings/household",
    operation_id="views_get_settings_household",
    summary="Settings > Household: the viewer, the household, its members and counts",
    responses=problem_responses(*_ERRORS),
)
async def get_settings_household(
    found: Viewer = Depends(viewer),  # noqa: B008
) -> SettingsHouseholdView:
    if found.household_id is None:
        return SettingsHouseholdView(viewer=await me(found), page=None)
    who, mine, settings, members, stores, places = await asyncio.gather(
        me(found),
        profile.get_profile(found),
        household.get_settings(found),
        household.list_members(found),
        _count(
            lambda cursor: kitchen.list_stores(MAX_PAGE_LIMIT, cursor, found),
            lambda page: list(page.stores),
            lambda page: page.next_cursor,
        ),
        _count(
            lambda cursor: kitchen.list_fridge_locations(MAX_PAGE_LIMIT, cursor, found),
            lambda page: list(page.locations),
            lambda page: page.next_cursor,
        ),
    )
    return SettingsHouseholdView(
        viewer=who,
        page=SettingsHouseholdPage(
            profile=mine,
            settings=settings,
            members=members,
            store_count=stores,
            place_count=places,
        ),
    )


@router.get(
    "/settings/household/invites",
    operation_id="views_get_settings_household_invites",
    summary="Settings > Household > Invites: the viewer, the household and its invites",
    responses=problem_responses(*_ERRORS),
)
async def get_settings_household_invites(
    found: Viewer = Depends(viewer),  # noqa: B008
) -> SettingsHouseholdInvitesView:
    if found.household_id is None:
        return SettingsHouseholdInvitesView(viewer=await me(found), page=None)
    may_invite = "member.manage" in found.allowed_actions

    async def invites() -> InviteList | None:
        return await household.list_invites(found) if may_invite else None

    who, mine, settings, listed = await asyncio.gather(
        me(found),
        profile.get_profile(found),
        household.get_settings(found),
        invites(),
    )
    return SettingsHouseholdInvitesView(
        viewer=who,
        page=SettingsHouseholdInvitesPage(
            profile=mine,
            settings=settings,
            invites=listed,
        ),
    )
