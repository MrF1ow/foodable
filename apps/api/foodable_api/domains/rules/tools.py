"""The rules tools: thin adapters over ``service`` (``mcp/tools/rules.ts``)."""

from fastmcp import FastMCP
from fastmcp.tools.base import ToolResult
from mcp_types import TextContent

from foodable_api.core.errors import ApiError, Code
from foodable_api.core.tool_context import current_context
from foodable_api.domains.rules import service
from foodable_api.domains.rules.schemas import (
    GET_HOUSEHOLD_RULES_SPEC,
    SET_HOUSEHOLD_RULES_SPEC,
    Added,
    GetHouseholdRulesArgs,
    SetHouseholdRulesArgs,
)


async def get_household_rules(_args: GetHouseholdRulesArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        rules = await service.household_rules(ctx.actor, household_id)
        return ToolResult(
            content=[TextContent(text=service.rules_text(rules))],
            structured_content=rules.model_dump(),
        )

    return await ctx.analytics("get_household_rules", handle)


async def set_household_rules(args: SetHouseholdRulesArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        store_rules = args.store_rules or []
        people = args.person or []
        if not store_rules and not people:
            raise ApiError(Code.invalid_input, service.NOTHING_TO_ADD)
        household_id = await ctx.caller_household_id()
        # Ask before anything is written, so a refusal leaves no part of the call
        # behind. Store rules are the managers'; a person's rules are their own
        # unless an owner or admin edits them.
        if store_rules:
            await ctx.require_can("stores.manage")
        for row in people:
            await ctx.require_can("rules.edit_person", row.user_id)
        added = Added()
        for rule in store_rules:
            await service.add_store_rule(
                ctx.actor, household_id, rule.store_id, rule.body
            )
            added.store_rules += 1
        for row in people:
            for body in row.rules or []:
                await service.add_person_rule(
                    ctx.actor, household_id, row.user_id, body
                )
                added.person_rules += 1
            for allergen in row.allergens or []:
                await service.add_allergen(
                    ctx.actor,
                    household_id,
                    row.user_id,
                    allergen.allergen,
                    allergen.other_label,
                )
                added.allergens += 1
            for name in row.dislikes or []:
                await service.add_dislike(ctx.actor, household_id, row.user_id, name)
                added.dislikes += 1
        return ToolResult(
            content=[TextContent(text=service.added_text(added))],
            structured_content={"added": added.model_dump()},
        )

    return await ctx.analytics("set_household_rules", handle)


def register(mcp: FastMCP) -> None:
    mcp.add_tool(
        GET_HOUSEHOLD_RULES_SPEC.tool(GetHouseholdRulesArgs, get_household_rules)
    )
    mcp.add_tool(
        SET_HOUSEHOLD_RULES_SPEC.tool(SetHouseholdRulesArgs, set_household_rules)
    )
