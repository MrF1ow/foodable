"""The notification-settings tools: thin adapters over ``service``
(``mcp/tools/notices.ts``). They act for the acting person only."""

from fastmcp import FastMCP
from fastmcp.tools.base import ToolResult
from mcp_types import TextContent

from foodable_api.core.tool_context import current_context
from foodable_api.domains.settings import service
from foodable_api.domains.settings.schemas import (
    GET_NOTIFICATION_SETTINGS_SPEC,
    SET_NOTIFICATION_SETTINGS_SPEC,
    GetNotificationSettingsArgs,
    SetNotificationSettingsArgs,
)


async def get_notification_settings(_args: GetNotificationSettingsArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        person = await ctx.caller_actor()
        settings = await service.settings_for(
            ctx.actor, person.household_id, person.user_id
        )
        return ToolResult(
            content=[TextContent(text=service.settings_text(settings))],
            structured_content={"settings": [s.model_dump() for s in settings]},
        )

    return await ctx.analytics("get_notification_settings", handle)


async def set_notification_settings(args: SetNotificationSettingsArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        person = await ctx.caller_actor()
        setting = await service.set_setting(
            ctx.actor,
            person.household_id,
            (person.user_id, person.role),
            args.kind,
            args.enabled,
        )
        return ToolResult(
            content=[TextContent(text=service.setting_text(setting))],
            structured_content=setting.model_dump(),
        )

    return await ctx.analytics("set_notification_settings", handle)


def register(mcp: FastMCP) -> None:
    mcp.add_tool(
        GET_NOTIFICATION_SETTINGS_SPEC.tool(
            GetNotificationSettingsArgs, get_notification_settings
        )
    )
    mcp.add_tool(
        SET_NOTIFICATION_SETTINGS_SPEC.tool(
            SetNotificationSettingsArgs, set_notification_settings
        )
    )
