"""The kitchen tools: thin adapters over the kitchen services (``mcp/tools/fridge.ts``,
``fridge-admin.ts``, ``grocery.ts``, ``grocery-admin.ts``, ``stores.ts``)."""

from contextlib import nullcontext
from typing import Any, cast

from fastmcp import FastMCP
from fastmcp.tools.base import ToolResult

from foodable_api.core.db import run
from foodable_api.core.guard import destructive_outcome
from foodable_api.core.js_number import js_json
from foodable_api.core.mcp import text_result
from foodable_api.core.tool_context import current_context
from foodable_api.domains.foods import service as foods
from foodable_api.domains.foods.service import id_tag
from foodable_api.domains.kitchen import service
from foodable_api.domains.kitchen.schemas import (
    ADD_FRIDGE_ITEM_SPEC,
    ADD_FRIDGE_LOCATION_SPEC,
    ADD_GROCERY_LINE_SPEC,
    CHECK_GROCERY_LINE_SPEC,
    CLEAR_CHECKED_GROCERY_LINES_SPEC,
    CLEAR_GROCERY_LIST_SPEC,
    CREATE_STORE_SPEC,
    DELETE_FRIDGE_ITEM_SPEC,
    DELETE_FRIDGE_ITEMS_SPEC,
    DELETE_FRIDGE_LOCATION_SPEC,
    DELETE_GROCERY_LINE_SPEC,
    DELETE_GROCERY_LINES_SPEC,
    DELETE_STORE_SPEC,
    DISCARD_FRIDGE_ITEM_SPEC,
    EAT_FRIDGE_ITEM_SPEC,
    GET_FRIDGE_SPEC,
    LIST_EXPIRING_SPEC,
    LIST_GROCERY_LINES_SPEC,
    LIST_STORES_SPEC,
    MOVE_FRIDGE_ITEMS_SPEC,
    MOVE_GROCERY_LINES_SPEC,
    PUT_AWAY_GROCERY_LINES_SPEC,
    REORDER_STORES_SPEC,
    SET_STORE_SECTIONS_SPEC,
    UPDATE_FRIDGE_ITEM_SPEC,
    UPDATE_GROCERY_LINE_SPEC,
    UPDATE_STORE_SPEC,
    AddFridgeItemArgs,
    AddFridgeLocationArgs,
    AddGroceryLineArgs,
    CheckGroceryLineArgs,
    ClearCheckedGroceryLinesArgs,
    ClearGroceryListArgs,
    CreateStoreArgs,
    DeleteFridgeItemArgs,
    DeleteFridgeItemsArgs,
    DeleteFridgeLocationArgs,
    DeleteGroceryLineArgs,
    DeleteGroceryLinesArgs,
    DeleteStoreArgs,
    DiscardFridgeItemArgs,
    EatFridgeItemArgs,
    GetFridgeArgs,
    ListExpiringArgs,
    ListGroceryLinesArgs,
    ListStoresArgs,
    MoveFridgeItemsArgs,
    MoveGroceryLinesArgs,
    PutAwayGroceryLinesArgs,
    ReorderStoresArgs,
    SetStoreSectionsArgs,
    UpdateFridgeItemArgs,
    UpdateGroceryLineArgs,
    UpdateStoreArgs,
    widget_meta,
)


def _on_similar(on_similar: str | None, new_food: bool | None) -> Any:
    """``onSimilarFor``: ``new_food`` creates; otherwise ask unless told."""
    if new_food is True:
        return "create"
    return on_similar or "ask"


def _with_value(result: object) -> object:
    """A guarded write's ``(text, value)`` as text plus ``structuredContent``; a
    refusal as it came."""
    if isinstance(result, tuple):
        text, value = cast(tuple[str, Any], result)
        return text_result(text, js_json(value))
    return result


# ---- the fridge


async def get_fridge(_args: GetFridgeArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        text, payload = await service.get_fridge(ctx.actor, household_id)
        return text_result(text, payload)

    return await ctx.analytics("get_fridge", handle)


async def add_fridge_location(args: AddFridgeLocationArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        location = await service.add_location(ctx.actor, household_id, args.name)
        return text_result(
            f"Added {location.name}{id_tag(location.id, 'location_id')}",
            {"id": location.id, "name": location.name},
        )

    return await ctx.analytics("add_fridge_location", handle)


async def delete_fridge_location(args: DeleteFridgeLocationArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        return await service.delete_location_as_agent(ctx.caller, args.id)

    return await ctx.analytics(
        "delete_fridge_location", handle, outcome=destructive_outcome
    )


async def add_fridge_item(args: AddFridgeItemArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        try:
            prepared = await service.prepare_add(
                ctx.actor,
                household_id,
                location_id=args.location_id,
                kind=args.kind,
                amount=args.amount,
                name=args.name,
                unit=args.unit,
                food_id=args.food_id,
                barcode=args.barcode,
                on_similar=_on_similar(args.on_similar, args.new_food),
            )
        except foods.SimilarFoodsError as err:
            return text_result(
                foods.similar_foods_text(err.entries),
                {
                    "status": "similar_foods",
                    "similar_foods": foods.similar_foods_wire(err.entries),
                    "id": None,
                    "display_name": None,
                    "amount": None,
                    "unit": None,
                },
            )
        item = await service.add_item(ctx.actor, household_id, prepared)
        return text_result(
            f"Added {item.display_name} {service.js(item.amount)} {item.unit}"
            f"{id_tag(item.id)}",
            js_json(
                {
                    "status": "ok",
                    "similar_foods": [],
                    "id": item.id,
                    "display_name": item.display_name,
                    "amount": item.amount,
                    "unit": item.unit,
                }
            ),
        )

    return await ctx.analytics("add_fridge_item", handle)


class _MoveRefusedError(Exception):
    def __init__(self, result: object) -> None:
        super().__init__("move refused")
        self.result = result


async def update_fridge_item(args: UpdateFridgeItemArgs) -> object:
    """A move is the guarded ``move_fridge_items`` write. With an amount too, both
    run in one transaction, so a refused move or a refused amount changes nothing.
    An amount edit is not guarded: it writes an ``adjust`` movement to the stock
    ledger, keeps the item (the amount stays above zero; removing one is
    ``discard_fridge_item``), and adding or eating changes stock unguarded too."""
    ctx = current_context()

    async def handle() -> object:
        household_id = await ctx.caller_household_id()
        if args.amount is None and args.location_id is None:
            raise ValueError("Pass amount and/or location_id.")
        said = [f"Updated fridge item {args.id}."]

        async def set_amount(amount: float) -> None:
            updated = await service.update_quantity(
                ctx.actor, household_id, args.id, amount, args.unit
            )
            if updated is None:
                raise ValueError(f"No fridge item found with id {args.id}.")

        amount, location_id = args.amount, args.location_id
        if location_id is None:
            if amount is not None:
                await set_amount(amount)
            return " ".join(said)
        joins = amount is not None
        try:
            async with run(ctx.actor) if joins else nullcontext():
                moved = await service.move_items_as_agent(
                    ctx.caller, [args.id], location_id, joins_open_run=joins
                )
                if not isinstance(moved, tuple):
                    raise _MoveRefusedError(moved)
                said.append(cast(tuple[str, Any], moved)[0])
                if amount is not None:
                    await set_amount(amount)
        except _MoveRefusedError as refused:
            return refused.result
        return " ".join(said)

    return await ctx.analytics(
        "update_fridge_item", handle, outcome=destructive_outcome
    )


async def delete_fridge_item(args: DeleteFridgeItemArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        return await service.delete_item_as_agent(ctx.caller, args.id)

    return await ctx.analytics(
        "delete_fridge_item", handle, outcome=destructive_outcome
    )


async def list_expiring(args: ListExpiringArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        days = args.days if args.days is not None else 3
        text, payload = await service.expiring(ctx.actor, household_id, days)
        return text_result(text, payload)

    return await ctx.analytics("list_expiring", handle)


async def eat_fridge_item(args: EatFridgeItemArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        eater = (
            await ctx.require_acting_member_id(args.member_id)
            if args.member_id
            else await ctx.actor_user_id(None)
        )
        eaten = await service.eat(
            ctx.actor, household_id, eater, args.id, args.amount, args.meal_type
        )
        return text_result(
            eaten.text,
            js_json({"shortfall": eaten.shortfall, "meal_id": eaten.meal_id}),
        )

    return await ctx.analytics("eat_fridge_item", handle)


async def discard_fridge_item(args: DiscardFridgeItemArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        return await service.discard_as_agent(ctx.caller, args.id, args.amount)

    return await ctx.analytics(
        "discard_fridge_item", handle, outcome=destructive_outcome
    )


async def move_fridge_items(args: MoveFridgeItemsArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        return _with_value(
            await service.move_items_as_agent(ctx.caller, args.ids, args.location_id)
        )

    return await ctx.analytics("move_fridge_items", handle, outcome=destructive_outcome)


async def delete_fridge_items(args: DeleteFridgeItemsArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        return _with_value(await service.delete_items_as_agent(ctx.caller, args.ids))

    return await ctx.analytics(
        "delete_fridge_items", handle, outcome=destructive_outcome
    )


# ---- the grocery list


async def list_grocery_lines(_args: ListGroceryLinesArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        text, payload = await service.list_grocery(ctx.actor, household_id)
        return text_result(text, payload)

    return await ctx.analytics("list_grocery_lines", handle)


async def add_grocery_line(args: AddGroceryLineArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        try:
            added = await service.add_line(
                ctx.actor,
                household_id,
                kind=args.kind,
                store_id=args.store_id,
                section_id=args.section_id,
                amount=args.amount,
                unit=args.unit if args.kind == "food" else (args.unit or ""),
                name=args.name or "",
                barcode=args.barcode,
                food_id=args.food_id,
                on_similar=_on_similar(args.on_similar, args.new_food),
                reuse_listed=True,
            )
        except foods.SimilarFoodsError as err:
            return text_result(
                foods.similar_foods_text(err.entries),
                {
                    "status": "similar_foods",
                    "similar_foods": foods.similar_foods_wire(err.entries),
                    "already_on_list": False,
                    "id": None,
                    "display_name": None,
                    "already_have": None,
                    "store_id": None,
                    "amount": None,
                    "unit": None,
                    "notices": [],
                },
            )
        text, payload = await service.add_line_answer(
            ctx.actor, household_id, added, args.store_id is not None
        )
        return text_result(text, payload)

    return await ctx.analytics("add_grocery_line", handle)


async def check_grocery_line(args: CheckGroceryLineArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        household_id = await ctx.caller_household_id()
        checked = args.checked if args.checked is not None else True
        line = await service.check_line(ctx.actor, household_id, args.id, checked)
        if line is None:
            raise ValueError(f"No grocery line found with id {args.id}.")
        return (
            f"Checked {line.display_name}. Fridge unchanged."
            if line.checked
            else f"Unchecked {line.display_name}."
        )

    return await ctx.analytics("check_grocery_line", handle)


async def delete_grocery_line(args: DeleteGroceryLineArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        return await service.delete_line_as_agent(ctx.caller, args.id)

    return await ctx.analytics(
        "delete_grocery_line", handle, outcome=destructive_outcome
    )


async def clear_checked_grocery_lines(_args: ClearCheckedGroceryLinesArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        return await service.clear_checked_as_agent(ctx.caller)

    return await ctx.analytics(
        "clear_checked_grocery_lines", handle, outcome=destructive_outcome
    )


async def put_away_grocery_lines(args: PutAwayGroceryLinesArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        text, payload = await service.put_away(
            ctx.actor,
            household_id,
            args.line_ids,
            location_id=args.location_id,
            product_food_ids=args.product_food_ids,
            amounts=[(a.line_id, a.amount, a.unit) for a in args.amounts or []],
        )
        return text_result(text, payload)

    return await ctx.analytics("put_away_grocery_lines", handle)


async def clear_grocery_list(args: ClearGroceryListArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        return _with_value(await service.clear_list_as_agent(ctx.caller, args.store_id))

    return await ctx.analytics(
        "clear_grocery_list", handle, outcome=destructive_outcome
    )


async def move_grocery_lines(args: MoveGroceryLinesArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        return _with_value(
            await service.move_lines_as_agent(
                ctx.caller, args.line_ids, args.store_id, args.section
            )
        )

    return await ctx.analytics(
        "move_grocery_lines", handle, outcome=destructive_outcome
    )


async def update_grocery_line(args: UpdateGroceryLineArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        return _with_value(
            await service.update_line_as_agent(
                ctx.caller,
                args.id,
                amount=args.amount,
                unit=args.unit,
                note=args.note if "note" in args.model_fields_set else service.UNSET,
                store_id=args.store_id,
                section=args.section,
            )
        )

    return await ctx.analytics(
        "update_grocery_line", handle, outcome=destructive_outcome
    )


async def delete_grocery_lines(args: DeleteGroceryLinesArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        return _with_value(await service.delete_lines_as_agent(ctx.caller, args.ids))

    return await ctx.analytics(
        "delete_grocery_lines", handle, outcome=destructive_outcome
    )


# ---- stores and sections (owner or admin)


async def list_stores(_args: ListStoresArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        text, payload = await service.list_all(ctx.actor, household_id)
        return text_result(text, payload)

    return await ctx.analytics("list_stores", handle)


async def create_store(args: CreateStoreArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_manager_household_id()
        store, sections = await service.create_store(
            ctx.actor, household_id, args.name, args.sections
        )
        listed = ", ".join(f"{s.name}{id_tag(s.id, 'section_id')}" for s in sections)
        return text_result(
            f"Added store {store.name} with "
            f"{service.plural(len(sections), 'section')}: {listed}."
            f"{id_tag(store.id, 'store_id')}",
            {
                "id": store.id,
                "name": store.name,
                "sections": service.sections_wire(sections, {}),
            },
        )

    return await ctx.analytics("create_store", handle)


async def update_store(args: UpdateStoreArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        await ctx.caller_manager_household_id()
        if (
            args.name is None
            and args.is_default is None
            and args.use_usual_store is None
        ):
            raise ValueError(
                "Nothing to change: pass name, is_default or use_usual_store."
            )
        return _with_value(
            await service.update_store_as_agent(
                ctx.caller,
                args.id,
                name=args.name,
                is_default=args.is_default,
                use_usual_store=args.use_usual_store,
            )
        )

    return await ctx.analytics("update_store", handle, outcome=destructive_outcome)


async def delete_store(args: DeleteStoreArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        await ctx.caller_manager_household_id()
        return _with_value(
            await service.delete_store_as_agent(
                ctx.caller, args.id, args.lines, args.move_to
            )
        )

    return await ctx.analytics("delete_store", handle, outcome=destructive_outcome)


async def reorder_stores(args: ReorderStoresArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        await ctx.caller_manager_household_id()
        return _with_value(await service.reorder_as_agent(ctx.caller, args.ordered_ids))

    return await ctx.analytics("reorder_stores", handle, outcome=destructive_outcome)


async def set_store_sections(args: SetStoreSectionsArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        await ctx.caller_manager_household_id()
        if not (
            args.remove
            or args.add
            or args.rename
            or args.hide
            or args.show
            or args.order
        ):
            raise ValueError(
                "Nothing to change: pass remove, add, rename, hide, show or order."
            )
        change = service.SectionsChange(
            remove=args.remove or (),
            add=args.add or (),
            rename=[(r.section, r.name) for r in args.rename or ()],
            hide=args.hide or (),
            show=args.show or (),
            order=args.order or (),
        )
        return _with_value(
            await service.set_sections_as_agent(ctx.caller, args.store_id, change)
        )

    return await ctx.analytics(
        "set_store_sections", handle, outcome=destructive_outcome
    )


def register(mcp: FastMCP) -> None:
    mcp.add_tool(
        GET_FRIDGE_SPEC.tool(
            GetFridgeArgs, get_fridge, widget_meta=widget_meta("fridge")
        )
    )
    mcp.add_tool(
        ADD_FRIDGE_LOCATION_SPEC.tool(AddFridgeLocationArgs, add_fridge_location)
    )
    mcp.add_tool(
        DELETE_FRIDGE_LOCATION_SPEC.tool(
            DeleteFridgeLocationArgs, delete_fridge_location
        )
    )
    mcp.add_tool(ADD_FRIDGE_ITEM_SPEC.tool(AddFridgeItemArgs, add_fridge_item))
    mcp.add_tool(UPDATE_FRIDGE_ITEM_SPEC.tool(UpdateFridgeItemArgs, update_fridge_item))
    mcp.add_tool(DELETE_FRIDGE_ITEM_SPEC.tool(DeleteFridgeItemArgs, delete_fridge_item))
    mcp.add_tool(
        LIST_EXPIRING_SPEC.tool(
            ListExpiringArgs, list_expiring, widget_meta=widget_meta("use-soon")
        )
    )
    mcp.add_tool(EAT_FRIDGE_ITEM_SPEC.tool(EatFridgeItemArgs, eat_fridge_item))
    mcp.add_tool(
        DISCARD_FRIDGE_ITEM_SPEC.tool(DiscardFridgeItemArgs, discard_fridge_item)
    )
    mcp.add_tool(MOVE_FRIDGE_ITEMS_SPEC.tool(MoveFridgeItemsArgs, move_fridge_items))
    mcp.add_tool(
        DELETE_FRIDGE_ITEMS_SPEC.tool(DeleteFridgeItemsArgs, delete_fridge_items)
    )
    mcp.add_tool(
        LIST_GROCERY_LINES_SPEC.tool(
            ListGroceryLinesArgs,
            list_grocery_lines,
            widget_meta=widget_meta("grocery-list"),
        )
    )
    mcp.add_tool(ADD_GROCERY_LINE_SPEC.tool(AddGroceryLineArgs, add_grocery_line))
    mcp.add_tool(CHECK_GROCERY_LINE_SPEC.tool(CheckGroceryLineArgs, check_grocery_line))
    mcp.add_tool(
        DELETE_GROCERY_LINE_SPEC.tool(DeleteGroceryLineArgs, delete_grocery_line)
    )
    mcp.add_tool(
        CLEAR_CHECKED_GROCERY_LINES_SPEC.tool(
            ClearCheckedGroceryLinesArgs, clear_checked_grocery_lines
        )
    )
    mcp.add_tool(
        PUT_AWAY_GROCERY_LINES_SPEC.tool(
            PutAwayGroceryLinesArgs, put_away_grocery_lines
        )
    )
    mcp.add_tool(CLEAR_GROCERY_LIST_SPEC.tool(ClearGroceryListArgs, clear_grocery_list))
    mcp.add_tool(MOVE_GROCERY_LINES_SPEC.tool(MoveGroceryLinesArgs, move_grocery_lines))
    mcp.add_tool(
        UPDATE_GROCERY_LINE_SPEC.tool(UpdateGroceryLineArgs, update_grocery_line)
    )
    mcp.add_tool(
        DELETE_GROCERY_LINES_SPEC.tool(DeleteGroceryLinesArgs, delete_grocery_lines)
    )
    mcp.add_tool(LIST_STORES_SPEC.tool(ListStoresArgs, list_stores))
    mcp.add_tool(CREATE_STORE_SPEC.tool(CreateStoreArgs, create_store))
    mcp.add_tool(UPDATE_STORE_SPEC.tool(UpdateStoreArgs, update_store))
    mcp.add_tool(DELETE_STORE_SPEC.tool(DeleteStoreArgs, delete_store))
    mcp.add_tool(REORDER_STORES_SPEC.tool(ReorderStoresArgs, reorder_stores))
    mcp.add_tool(SET_STORE_SECTIONS_SPEC.tool(SetStoreSectionsArgs, set_store_sections))
