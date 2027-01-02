"""The household tools: thin adapters over ``service`` (``mcp/tools/household.ts``).

Adding people, roles, ownership, removing a person and the bot token stay in the app
(Settings > Household): there is no tool for them, as there was none in TS. None of
these tools runs through the agent guard: TS ran none of them through
``runDestructive``. ``delete_account`` still needs the guard's two switches On (it
has no snapshot to undo), so an agent cannot erase an account its person left Off.
"""

from fastmcp import FastMCP
from fastmcp.tools.base import ToolResult
from mcp_types import TextContent

from foodable_api.core.actor import HouseholdActor
from foodable_api.core.analytics import DELETED_ACCOUNT_ANALYTICS_ID, with_analytics
from foodable_api.core.errors import tool_error
from foodable_api.core.guard import AgentActionsDisabledError, agent_refusal_text
from foodable_api.core.tool_context import current_context, refused
from foodable_api.domains.household import service
from foodable_api.domains.household.schemas import (
    DELETE_ACCOUNT_SPEC,
    GET_HOUSEHOLD_CONFIG_SPEC,
    LIST_MEMBERS_SPEC,
    UPDATE_HOUSEHOLD_CONFIG_SPEC,
    DeleteAccountArgs,
    GetHouseholdConfigArgs,
    ListMembersArgs,
    UpdateHouseholdConfigArgs,
)

HOUSEHOLD_CANNOT_DELETE_ACCOUNT = (
    "Household tokens cannot delete accounts. Sign in as the user instead."
)


async def list_members(_args: ListMembersArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        members = await service.list_members(ctx.actor, household_id)
        return ToolResult(
            content=[TextContent(text=service.members_text(members))],
            structured_content={"members": members},
        )

    return await ctx.analytics("list_members", handle)


async def get_household_config(_args: GetHouseholdConfigArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        config = await service.config_wire(ctx.actor, household_id)
        return ToolResult(
            content=[TextContent(text=service.config_text(config))],
            structured_content=config,
        )

    return await ctx.analytics("get_household_config", handle)


async def update_household_config(args: UpdateHouseholdConfigArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        # The change is read before the caller is: a bad change is refused as such
        # whoever sends it.
        patch = service.parse_config_patch(args.model_dump(exclude_unset=True))
        household_id = await ctx.caller_manager_household_id()
        config = await service.update_config(ctx.actor, household_id, patch)
        return ToolResult(
            content=[TextContent(text=service.updated_text(config))],
            structured_content=config,
        )

    return await ctx.analytics("update_household_config", handle)


async def delete_account(args: DeleteAccountArgs) -> object:
    ctx = current_context()
    actor = ctx.actor

    async def handle() -> ToolResult:
        if isinstance(actor, HouseholdActor):
            raise refused(HOUSEHOLD_CANNOT_DELETE_ACCOUNT)
        if not args.confirm:
            return ToolResult(
                content=[
                    TextContent(text="Account deletion cancelled. No data was removed.")
                ]
            )
        try:
            await service.delete_account(
                actor.user_id, actor.household_id, by_agent=True
            )
        except AgentActionsDisabledError as err:
            return tool_error(agent_refusal_text(err))
        return ToolResult(
            content=[
                TextContent(
                    text="Your account and all associated data have been permanently "
                    "deleted."
                )
            ]
        )

    # The deletion erases the person's analytics first, so the row recorded after it
    # must not carry the id it just erased. A cancelled call keeps the caller's id.
    return await with_analytics(
        "delete_account",
        handle,
        actor=actor,
        user_id=DELETED_ACCOUNT_ANALYTICS_ID if args.confirm else None,
    )


def register(mcp: FastMCP) -> None:
    mcp.add_tool(LIST_MEMBERS_SPEC.tool(ListMembersArgs, list_members))
    mcp.add_tool(
        GET_HOUSEHOLD_CONFIG_SPEC.tool(GetHouseholdConfigArgs, get_household_config)
    )
    mcp.add_tool(
        UPDATE_HOUSEHOLD_CONFIG_SPEC.tool(
            UpdateHouseholdConfigArgs, update_household_config
        )
    )
    mcp.add_tool(DELETE_ACCOUNT_SPEC.tool(DeleteAccountArgs, delete_account))
