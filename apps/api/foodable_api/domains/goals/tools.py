"""The goals tools: thin adapters over ``service`` and the nutrition service's
progress (``mcp/tools/goals.ts``)."""

from fastmcp import FastMCP

from foodable_api.core.guard import destructive_outcome
from foodable_api.core.tool_context import current_context
from foodable_api.domains.goals import service
from foodable_api.domains.goals.schemas import (
    GET_GOAL_PROGRESS_SPEC,
    SET_NUTRITION_GOALS_SPEC,
    GetGoalProgressArgs,
    SetNutritionGoalsArgs,
)
from foodable_api.domains.nutrition import service as nutrition
from foodable_api.domains.nutrition.schemas import widget_meta

_GIVEN = (*service.GOAL_TARGET_ARGS, "goal_name", "goal_note")


async def set_nutrition_goals(args: SetNutritionGoalsArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        user_id = await ctx.write_user_id(args.user_id, args.target_member)
        display = await nutrition.display_for(ctx.actor)
        given = {k: getattr(args, k) for k in _GIVEN if k in args.model_fields_set}
        return await service.set_goals(
            ctx.caller,
            user_id,
            service.GoalsWrite(
                given=given,
                unit=args.unit,
                date=args.date,
                start=args.from_,
                end=args.to,
                clear=args.clear,
            ),
            display.alcohol,
            ctx.caller_household_id,
        )

    return await ctx.analytics(
        "set_nutrition_goals", handle, outcome=destructive_outcome
    )


async def get_goal_progress(args: GetGoalProgressArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        user_id = await ctx.actor_user_id(args.user_id, "read")
        display = await nutrition.display_for(ctx.actor)
        return await nutrition.goal_progress_result(
            ctx.actor, user_id, args.date, display
        )

    return await ctx.analytics(
        "get_goal_progress",
        handle,
        args={"date": args.date if args.date is not None else "today"},
    )


def register(mcp: FastMCP) -> None:
    mcp.add_tool(
        SET_NUTRITION_GOALS_SPEC.tool(SetNutritionGoalsArgs, set_nutrition_goals)
    )
    mcp.add_tool(
        GET_GOAL_PROGRESS_SPEC.tool(
            GetGoalProgressArgs,
            get_goal_progress,
            widget_meta=widget_meta("goal-progress"),
        )
    )
