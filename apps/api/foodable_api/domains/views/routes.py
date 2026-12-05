"""``/api/v1/views``: one read per web page that would otherwise fan out (I8).

Each view resolves the viewer once (``Depends(viewer)``), embeds ``GET /api/v1/me``'s
answer, and fills the page from the same route functions that serve each resource on
its own, so a view and its parts can never disagree. The parts run concurrently.
"""

import asyncio
from collections.abc import Awaitable, Callable
from uuid import UUID

from fastapi import APIRouter, Depends

from foodable_api.core.auth.routes import me
from foodable_api.core.auth.viewer import Viewer, viewer
from foodable_api.core.db import MAX_PAGE_LIMIT
from foodable_api.core.errors import ApiError, Code, problem_responses
from foodable_api.domains.agent import routes as agent
from foodable_api.domains.foods import routes as foods
from foodable_api.domains.foods.schemas import ProductPageOut
from foodable_api.domains.goals import routes as goals
from foodable_api.domains.household import routes as household
from foodable_api.domains.household.schemas import InviteList
from foodable_api.domains.kitchen import routes as kitchen
from foodable_api.domains.notices import routes as notices
from foodable_api.domains.profile import routes as profile
from foodable_api.domains.recipes import routes as recipes
from foodable_api.domains.recipes import service as recipes_service
from foodable_api.domains.recipes.schemas import PlanRows, RecipeRows, ShareLinkList
from foodable_api.domains.rules import routes as rules
from foodable_api.domains.views.schemas import (
    KitchenFridgePage,
    KitchenFridgeView,
    KitchenGroceriesPage,
    KitchenGroceriesView,
    KitchenProductPage,
    KitchenProductView,
    KitchenUsualsPage,
    KitchenUsualsView,
    RecipeListPage,
    RecipeListView,
    RecipePagePage,
    RecipePageView,
    RecipeWeekPage,
    RecipeWeekView,
    SettingsAiConnectionsPage,
    SettingsAiConnectionsView,
    SettingsDuplicatesPage,
    SettingsDuplicatesView,
    SettingsGoalsPage,
    SettingsGoalsView,
    SettingsHouseholdInvitesPage,
    SettingsHouseholdInvitesView,
    SettingsHouseholdPage,
    SettingsHouseholdView,
    SettingsPage,
    SettingsPlacesPage,
    SettingsPlacesView,
    SettingsSavedPage,
    SettingsSavedView,
    SettingsSharedLinksPage,
    SettingsSharedLinksView,
    SettingsStoresPage,
    SettingsStoresView,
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

    async def share_links() -> int | None:
        try:
            return len((await recipes.list_share_links(found)).links)
        except ApiError as error:
            if error.code == Code.not_found:
                return None
            raise

    (who, mine, settings, members, stores, places), links = await asyncio.gather(
        asyncio.gather(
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
                lambda cursor: kitchen.list_fridge_locations(
                    MAX_PAGE_LIMIT, cursor, found
                ),
                lambda page: list(page.locations),
                lambda page: page.next_cursor,
            ),
        ),
        share_links(),
    )
    return SettingsHouseholdView(
        viewer=who,
        page=SettingsHouseholdPage(
            profile=mine,
            settings=settings,
            members=members,
            store_count=stores,
            place_count=places,
            share_link_count=links,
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


# ---- the Kitchen (P16)


@router.get(
    "/kitchen-pages/fridge",
    operation_id="views_get_kitchen_fridge",
    summary="Kitchen > Fridge: the viewer, the fridge, the catalog and the list",
    responses=problem_responses(*_ERRORS),
)
async def get_kitchen_fridge(
    found: Viewer = Depends(viewer),  # noqa: B008
) -> KitchenFridgeView:
    if found.household_id is None:
        return KitchenFridgeView(viewer=await me(found), page=None)
    who, mine, fridge, catalog, grocery, score = await asyncio.gather(
        me(found),
        profile.get_profile(found),
        kitchen.list_fridge_rows(found),
        foods.list_food_rows([], found),
        kitchen.list_grocery_rows(found),
        foods.get_own_score_settings(found),
    )
    return KitchenFridgeView(
        viewer=who,
        page=KitchenFridgePage(
            profile=mine, fridge=fridge, foods=catalog, grocery=grocery, score=score
        ),
    )


@router.get(
    "/kitchen-pages/groceries",
    operation_id="views_get_kitchen_groceries",
    summary="Kitchen > Groceries: the viewer, the list, the fridge, the catalog and rules",
    responses=problem_responses(*_ERRORS),
)
async def get_kitchen_groceries(
    found: Viewer = Depends(viewer),  # noqa: B008
) -> KitchenGroceriesView:
    if found.household_id is None:
        return KitchenGroceriesView(viewer=await me(found), page=None)
    # Two gathers: ``asyncio.gather`` is typed for up to six awaitables.
    (
        (who, mine, grocery, fridge, household_rules, score),
        dismissals,
    ) = await asyncio.gather(
        asyncio.gather(
            me(found),
            profile.get_profile(found),
            kitchen.list_grocery_rows(found),
            kitchen.list_fridge_rows(found),
            rules.get_household_rules(found),
            foods.get_own_score_settings(found),
        ),
        notices.list_dismissals(found),
    )
    named = [
        UUID(row.food_id)
        for row in [*grocery.lines, *fridge.items]
        if row.food_id is not None
    ]
    catalog = await foods.list_food_rows(named, found)
    return KitchenGroceriesView(
        viewer=who,
        page=KitchenGroceriesPage(
            profile=mine,
            grocery=grocery,
            fridge=fridge,
            foods=catalog,
            rules=household_rules,
            score=score,
            dismissals=dismissals,
        ),
    )


@router.get(
    "/kitchen-pages/usuals",
    operation_id="views_get_kitchen_usuals",
    summary="Kitchen > Usuals: the viewer, the catalog, the list and the restock day",
    responses=problem_responses(*_ERRORS),
)
async def get_kitchen_usuals(
    found: Viewer = Depends(viewer),  # noqa: B008
) -> KitchenUsualsView:
    if found.household_id is None:
        return KitchenUsualsView(viewer=await me(found), page=None)
    who, mine, catalog, grocery, settings = await asyncio.gather(
        me(found),
        profile.get_profile(found),
        foods.list_food_rows([], found),
        kitchen.list_grocery_rows(found),
        household.get_settings(found),
    )
    return KitchenUsualsView(
        viewer=who,
        page=KitchenUsualsPage(
            profile=mine, foods=catalog, grocery=grocery, settings=settings
        ),
    )


@router.get(
    "/settings/stores",
    operation_id="views_get_settings_stores",
    summary="Settings > Household > Stores (and one store): the viewer, stores, rules",
    responses=problem_responses(*_ERRORS),
)
async def get_settings_stores(
    found: Viewer = Depends(viewer),  # noqa: B008
) -> SettingsStoresView:
    if found.household_id is None:
        return SettingsStoresView(viewer=await me(found), page=None)
    who, mine, grocery, household_rules = await asyncio.gather(
        me(found),
        profile.get_profile(found),
        kitchen.list_grocery_rows(found),
        rules.get_household_rules(found),
    )
    return SettingsStoresView(
        viewer=who,
        page=SettingsStoresPage(profile=mine, grocery=grocery, rules=household_rules),
    )


@router.get(
    "/settings/places",
    operation_id="views_get_settings_places",
    summary="Settings > Household > Fridge places: the viewer, places and items",
    responses=problem_responses(*_ERRORS),
)
async def get_settings_places(
    found: Viewer = Depends(viewer),  # noqa: B008
) -> SettingsPlacesView:
    if found.household_id is None:
        return SettingsPlacesView(viewer=await me(found), page=None)
    who, mine, fridge = await asyncio.gather(
        me(found), profile.get_profile(found), kitchen.list_fridge_rows(found)
    )
    return SettingsPlacesView(
        viewer=who, page=SettingsPlacesPage(profile=mine, fridge=fridge)
    )


@router.get(
    "/settings/saved",
    operation_id="views_get_settings_saved",
    summary="Saved foods & recipes: the viewer, the catalog and the recipes",
    responses=problem_responses(*_ERRORS),
)
async def get_settings_saved(
    found: Viewer = Depends(viewer),  # noqa: B008
) -> SettingsSavedView:
    if found.household_id is None:
        return SettingsSavedView(viewer=await me(found), page=None)
    who, mine, catalog, recipe_rows = await asyncio.gather(
        me(found),
        profile.get_profile(found),
        foods.list_food_rows([], found),
        recipes.list_recipe_rows(None, ingredients=False, found=found),
    )
    return SettingsSavedView(
        viewer=who,
        page=SettingsSavedPage(profile=mine, foods=catalog, recipes=recipe_rows),
    )


@router.get(
    "/kitchen-pages/products/{food_id}",
    operation_id="views_get_kitchen_product",
    summary="A food's product page: the viewer, the food, its score, fridge and list",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def get_kitchen_product(
    food_id: UUID,
    found: Viewer = Depends(viewer),  # noqa: B008
) -> KitchenProductView:
    if found.household_id is None:
        return KitchenProductView(viewer=await me(found), page=None)

    async def product() -> ProductPageOut | None:
        try:
            return await foods.get_product_page(food_id, found)
        except ApiError as error:
            if error.code == Code.not_found:
                return None
            raise

    who, mine, item, fridge, grocery = await asyncio.gather(
        me(found),
        profile.get_profile(found),
        product(),
        kitchen.list_fridge_rows(found),
        kitchen.list_grocery_rows(found),
    )
    return KitchenProductView(
        viewer=who,
        page=KitchenProductPage(
            profile=mine, product=item, fridge=fridge, grocery=grocery
        ),
    )


@router.get(
    "/settings/possible-duplicates",
    operation_id="views_get_settings_possible_duplicates",
    summary="Possible duplicates (and one pair): the viewer, the pairs and use counts",
    responses=problem_responses(*_ERRORS),
)
async def get_settings_possible_duplicates(
    found: Viewer = Depends(viewer),  # noqa: B008
) -> SettingsDuplicatesView:
    if found.household_id is None:
        return SettingsDuplicatesView(viewer=await me(found), page=None)
    who, mine, duplicates = await asyncio.gather(
        me(found), profile.get_profile(found), foods.list_possible_duplicates(found)
    )
    return SettingsDuplicatesView(
        viewer=who, page=SettingsDuplicatesPage(profile=mine, duplicates=duplicates)
    )


# ---- the recipe pages (P17): the rows each page lays out, read at once


def _named_foods(
    recipe_rows: RecipeRows, week: PlanRows | None, *more: str | None
) -> list[UUID]:
    """Every food the rows name, so the catalog sends the archived ones too (the
    pages read them by id, as ``getFoodsByIds`` does)."""
    ids: dict[str, None] = {}
    for row in recipe_rows.ingredients:
        if row.food_id is not None:
            ids[row.food_id] = None
    for override in [
        *recipe_rows.overrides,
        *(week.overrides if week is not None else []),
    ]:
        if override.food_id is not None:
            ids[override.food_id] = None
    for food_id in more:
        if food_id is not None:
            ids[food_id] = None
    return [UUID(i) for i in ids]


@router.get(
    "/recipe-pages/list",
    operation_id="views_get_recipe_list",
    summary="Recipes: the viewer, every recipe, the catalog, the fridge and the week",
    responses=problem_responses(*_ERRORS),
)
async def get_recipe_list(
    found: Viewer = Depends(viewer),  # noqa: B008
) -> RecipeListView:
    if found.household_id is None:
        return RecipeListView(viewer=await me(found), page=None)
    who, mine, recipe_rows, fridge, week = await asyncio.gather(
        me(found),
        profile.get_profile(found),
        recipes.list_recipe_rows(None, found=found),
        kitchen.list_fridge_rows(found),
        recipes.list_plan_rows(found=found),
    )
    catalog = await foods.list_food_rows(
        _named_foods(recipe_rows, week, *(i.food_id for i in fridge.items)), found
    )
    return RecipeListView(
        viewer=who,
        page=RecipeListPage(
            profile=mine, recipes=recipe_rows, foods=catalog, fridge=fridge, week=week
        ),
    )


@router.get(
    "/recipe-pages/recipes/{recipe_id}",
    operation_id="views_get_recipe_page",
    summary="A recipe's page: the viewer, its rows, members, catalog, fridge, list, plans",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def get_recipe_page(
    recipe_id: UUID,
    found: Viewer = Depends(viewer),  # noqa: B008
) -> RecipePageView:
    """``recipes`` is empty when the recipe is not the household's (the page is the
    list with a 404). ``upcoming`` holds every plan of the next 57 days, the
    household's today on."""
    if found.household_id is None:
        return RecipePageView(viewer=await me(found), page=None)
    (who, mine, recipe_rows, members, fridge, grocery), upcoming = await asyncio.gather(
        asyncio.gather(
            me(found),
            profile.get_profile(found),
            recipes.list_recipe_rows(recipe_id, found=found),
            household.list_members(found),
            kitchen.list_fridge_rows(found),
            kitchen.list_grocery_rows(found),
        ),
        recipes.list_plan_rows(57, versions=False, found=found),
    )
    catalog = await foods.list_food_rows(
        _named_foods(recipe_rows, None, *(i.food_id for i in fridge.items)), found
    )
    return RecipePageView(
        viewer=who,
        page=RecipePagePage(
            profile=mine,
            recipes=recipe_rows,
            members=members,
            foods=catalog,
            fridge=fridge,
            grocery=grocery,
            upcoming=upcoming,
        ),
    )


@router.get(
    "/recipe-pages/week",
    operation_id="views_get_recipe_week",
    summary="This week as Today shows it: the plans, the recipes, the fridge, the catalog",
    responses=problem_responses(*_ERRORS),
)
async def get_recipe_week(
    found: Viewer = Depends(viewer),  # noqa: B008
) -> RecipeWeekView:
    if found.household_id is None:
        return RecipeWeekView(viewer=await me(found), page=None)
    who, mine, week, recipe_rows, fridge = await asyncio.gather(
        me(found),
        profile.get_profile(found),
        recipes.list_plan_rows(found=found),
        recipes.list_recipe_rows(None, found=found),
        kitchen.list_fridge_rows(found),
    )
    catalog = await foods.list_food_rows(
        _named_foods(recipe_rows, week, *(i.food_id for i in fridge.items)), found
    )
    return RecipeWeekView(
        viewer=who,
        page=RecipeWeekPage(
            profile=mine, week=week, recipes=recipe_rows, fridge=fridge, foods=catalog
        ),
    )


@router.get(
    "/settings/shared-links",
    operation_id="views_get_settings_shared_links",
    summary="Settings > Household > Shared links: the viewer, the links and their names",
    responses=problem_responses(*_ERRORS),
)
async def get_settings_shared_links(
    found: Viewer = Depends(viewer),  # noqa: B008
) -> SettingsSharedLinksView:
    """``links`` is null while ``mcp-share-links`` is off for the viewer."""
    if found.household_id is None:
        return SettingsSharedLinksView(viewer=await me(found), page=None)

    async def links() -> ShareLinkList | None:
        try:
            return await recipes.list_share_links(found)
        except ApiError as error:
            if error.code == Code.not_found:
                return None
            raise

    who, mine, listed, recipe_rows, members, timezone = await asyncio.gather(
        me(found),
        profile.get_profile(found),
        links(),
        recipes.list_recipe_rows(None, ingredients=False, found=found),
        household.list_members(found),
        recipes_service.household_timezone(found.actor, found.household_id),
    )
    return SettingsSharedLinksView(
        viewer=who,
        page=SettingsSharedLinksPage(
            profile=mine,
            links=listed,
            recipes=recipe_rows,
            members=members,
            timezone=timezone,
        ),
    )
