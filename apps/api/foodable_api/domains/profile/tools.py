"""The profile tools: thin adapters over ``service`` (``mcp/tools/profile.ts``).

Each tool resolves its person through the call's ``ToolContext`` (a write lands on
the person the agent acts for only; a read may name a peer), then asks the service.
Every call records one ``tool_analytics`` row, as ``withAnalytics`` does.
"""

from fastmcp import FastMCP

from foodable_api.core.tool_context import current_context
from foodable_api.domains.profile import service
from foodable_api.domains.profile.schemas import (
    GET_CURRENT_TIME_SPEC,
    GET_PROFILE_SPEC,
    SET_ALCOHOL_TRACKING_SPEC,
    SET_TIMEZONE_SPEC,
    SET_WEIGHT_UNIT_SPEC,
    SET_WIDGET_DISPLAY_SPEC,
    GetProfileArgs,
    SetAlcoholTrackingArgs,
    SetTimezoneArgs,
    SetWeightUnitArgs,
    SetWidgetDisplayArgs,
)


async def get_profile(args: GetProfileArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        user_id = await ctx.actor_user_id(args.user_id, "read")
        return service.profile_text(await service.get_profile(ctx.actor, user_id))

    return await ctx.analytics("get_profile", handle)


async def get_current_time(args: GetProfileArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        user_id = await ctx.actor_user_id(args.user_id, "read")
        profile = await service.get_profile(ctx.actor, user_id)
        return service.current_time_text(profile)

    return await ctx.analytics("get_current_time", handle)


async def set_timezone(args: SetTimezoneArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        user_id = await ctx.write_user_id(args.user_id, None)
        return await service.set_timezone(ctx.actor, user_id, args.timezone)

    return await ctx.analytics("set_timezone", handle)


async def set_weight_unit(args: SetWeightUnitArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        user_id = await ctx.write_user_id(args.user_id, None)
        return await service.set_weight_unit(ctx.actor, user_id, args.unit)

    return await ctx.analytics("set_weight_unit", handle)


async def set_widget_display(args: SetWidgetDisplayArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        user_id = await ctx.write_user_id(args.user_id, None)
        return await service.set_widget_display(ctx.actor, user_id, args.enabled)

    return await ctx.analytics("set_widget_display", handle)


async def set_alcohol_tracking(args: SetAlcoholTrackingArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        user_id = await ctx.write_user_id(args.user_id, None)
        return await service.set_alcohol_tracking(
            ctx.actor, user_id, args.enabled, args.drink_unit
        )

    return await ctx.analytics("set_alcohol_tracking", handle)


def register(mcp: FastMCP) -> None:
    mcp.add_tool(SET_WEIGHT_UNIT_SPEC.tool(SetWeightUnitArgs, set_weight_unit))
    mcp.add_tool(SET_WIDGET_DISPLAY_SPEC.tool(SetWidgetDisplayArgs, set_widget_display))
    mcp.add_tool(
        SET_ALCOHOL_TRACKING_SPEC.tool(SetAlcoholTrackingArgs, set_alcohol_tracking)
    )
    mcp.add_tool(GET_PROFILE_SPEC.tool(GetProfileArgs, get_profile))
    mcp.add_tool(SET_TIMEZONE_SPEC.tool(SetTimezoneArgs, set_timezone))
    mcp.add_tool(GET_CURRENT_TIME_SPEC.tool(GetProfileArgs, get_current_time))
