"""The water tools: thin adapters over ``service`` (``mcp/tools/water.ts``)."""

from fastmcp import FastMCP

from foodable_api.core.guard import destructive_outcome
from foodable_api.core.tool_context import current_context
from foodable_api.domains.profile import service as profile
from foodable_api.domains.water import service
from foodable_api.domains.water.schemas import (
    DELETE_WATER_SPEC,
    GET_WATER_SPEC,
    LOG_WATER_SPEC,
    DeleteWaterArgs,
    GetWaterArgs,
    LogWaterArgs,
)


async def log_water(args: LogWaterArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        user_id = await ctx.write_user_id(args.user_id, args.target_member)
        iso, note = await profile.resolve_write_timestamp(
            ctx.actor, user_id, args.logged_at
        )
        logged = await service.insert_water(
            ctx.actor, user_id, args.amount_ml, iso, args.notes, args.idempotency_key
        )
        return service.logged_text(logged, note)

    return await ctx.analytics("log_water", handle)


async def get_water(args: GetWaterArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        user_id = await ctx.actor_user_id(args.user_id, "read")
        return await service.water_text(
            ctx.actor, user_id, args.date, args.from_, args.to
        )

    return await ctx.analytics(
        "get_water", handle, args={"date": args.date, "from": args.from_, "to": args.to}
    )


async def delete_water(args: DeleteWaterArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        user_id = await ctx.write_user_id(args.user_id, args.target_member)
        return await service.delete_water_as_agent(ctx.caller, user_id, args.id)

    return await ctx.analytics("delete_water", handle, outcome=destructive_outcome)


def register(mcp: FastMCP) -> None:
    mcp.add_tool(LOG_WATER_SPEC.tool(LogWaterArgs, log_water))
    mcp.add_tool(GET_WATER_SPEC.tool(GetWaterArgs, get_water))
    mcp.add_tool(DELETE_WATER_SPEC.tool(DeleteWaterArgs, delete_water))
