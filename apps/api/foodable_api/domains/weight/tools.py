"""The weight tools: thin adapters over ``service`` (``mcp/tools/weight.ts``).

``get_weight_trends`` arrives with goals and insights (P10).
"""

from typing import Any

from fastmcp import FastMCP

from foodable_api.core.guard import destructive_outcome
from foodable_api.core.tool_context import current_context
from foodable_api.domains.profile import service as profile
from foodable_api.domains.weight import service
from foodable_api.domains.weight.schemas import (
    DELETE_WEIGHT_SPEC,
    GET_WEIGHT_SPEC,
    LOG_WEIGHT_SPEC,
    UPDATE_WEIGHT_SPEC,
    DeleteWeightArgs,
    GetWeightArgs,
    LogWeightArgs,
    UpdateWeightArgs,
)


async def log_weight(args: LogWeightArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        user_id = await ctx.write_user_id(args.user_id, args.target_member)
        iso, note = await profile.resolve_write_timestamp(
            ctx.actor, user_id, args.logged_at
        )
        unit = await service.write_unit(ctx.actor, user_id, args.unit)
        weight_g = service.assert_plausible(service.to_grams(args.weight, unit), unit)
        logged = await service.insert_weight(
            ctx.actor, user_id, weight_g, iso, args.notes, args.idempotency_key
        )
        return service.logged_text(logged, unit, note)

    return await ctx.analytics("log_weight", handle)


async def get_weight(args: GetWeightArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        user_id = await ctx.actor_user_id(args.user_id, "read")
        return await service.weight_text(
            ctx.actor, user_id, args.date, args.from_, args.to
        )

    return await ctx.analytics(
        "get_weight",
        handle,
        args={"date": args.date, "from": args.from_, "to": args.to},
    )


async def update_weight(args: UpdateWeightArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        user_id = await ctx.write_user_id(args.user_id, args.target_member)
        iso, note = await profile.resolve_write_timestamp(
            ctx.actor, user_id, args.logged_at
        )
        patch: dict[str, Any] = {}
        if args.weight is not None:
            unit = await service.write_unit(ctx.actor, user_id, args.unit)
            patch["weight_g"] = service.assert_plausible(
                service.to_grams(args.weight, unit), unit
            )
        else:
            unit = args.unit or await service.display_unit(ctx.actor, user_id)
        if iso is not None:
            patch["logged_at"] = iso
        if args.notes is not None:
            patch["notes"] = args.notes
        entry = await service.update_weight(ctx.actor, user_id, args.id, patch)
        return service.updated_text(entry, unit, note)

    return await ctx.analytics("update_weight", handle)


async def delete_weight(args: DeleteWeightArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        user_id = await ctx.write_user_id(args.user_id, args.target_member)
        return await service.delete_weight_as_agent(ctx.caller, user_id, args.id)

    return await ctx.analytics("delete_weight", handle, outcome=destructive_outcome)


def register(mcp: FastMCP) -> None:
    mcp.add_tool(LOG_WEIGHT_SPEC.tool(LogWeightArgs, log_weight))
    mcp.add_tool(GET_WEIGHT_SPEC.tool(GetWeightArgs, get_weight))
    mcp.add_tool(UPDATE_WEIGHT_SPEC.tool(UpdateWeightArgs, update_weight))
    mcp.add_tool(DELETE_WEIGHT_SPEC.tool(DeleteWeightArgs, delete_weight))
