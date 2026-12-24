"""``/api/v1/kitchen``: the fridge, the grocery list and the stores (what the web's
fridge, groceries and stores pages read and write).

A person's own writes run outside the agent-action guard, as the TypeScript web
routes do; every fridge change still goes through the ledger. An id the viewer's
household does not hold (unknown, gone, or another household's, which row level
security hides) is 404 ``not_found``.
"""

import base64
import binascii
import json
from collections.abc import Callable, Sequence
from dataclasses import asdict
from types import EllipsisType
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response

from foodable_api.core.auth.viewer import Viewer, member_viewer, require_action
from foodable_api.core.db import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT, Tx, run
from foodable_api.core.errors import ApiError, Code, problem_responses
from foodable_api.domains.foods import service as foods
from foodable_api.domains.kitchen import service
from foodable_api.domains.kitchen.schemas import (
    FridgeItemCreate,
    FridgeItemDiscard,
    FridgeItemDiscarded,
    FridgeItemEat,
    FridgeItemEaten,
    FridgeItemFreeze,
    FridgeItemList,
    FridgeItemOut,
    FridgeItemRow,
    FridgeItemToGrocery,
    FridgeItemUpdate,
    FridgeItemView,
    FridgeLocationCreate,
    FridgeLocationList,
    FridgeLocationOut,
    FridgeLocationRow,
    FridgeRows,
    GroceryLineCreate,
    GroceryLineList,
    GroceryLineOut,
    GroceryLineRow,
    GroceryLinesCleared,
    GroceryLineUpdate,
    GroceryLineView,
    GroceryPreferencesRow,
    GroceryRows,
    GrocerySectionRow,
    GroceryStoreRow,
    OrderChange,
    PutAwayDone,
    PutAwayMany,
    PutAwayOne,
    PutAwayOut,
    ShortfallOut,
    StoreCreate,
    StoreList,
    StoreOut,
    StorePreferencesUpdate,
    StoreRename,
    StoreSectionCreate,
    StoreSectionUpdate,
)

router = APIRouter(prefix="/api/v1/kitchen", tags=["kitchen"])

_ERRORS = (Code.unauthenticated, Code.no_household)
# The web's gates: a member reads and writes the fridge and the list
# (``requireMember``); adding a place (``POST /household/places``) and changing the
# stores (``/household/stores``) are ``requireManager``, owner or admin.
_STORES_MANAGER = require_action("stores.manage")
_PLACES_MANAGER = require_action("household.manage")


def _household(found: Viewer) -> str:
    return str(found.household_id)


# ---- paging: the kitchen's lists are read whole and handed out a page at a time


def _cursor_at(position: int, row_id: str) -> str:
    raw = json.dumps([position, row_id], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _read_cursor(cursor: str) -> tuple[int, str]:
    """``(position, id)`` of the last row a page handed out; 422 for a cursor that
    is not one of ours."""
    try:
        position, row_id = json.loads(
            base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        )
        if type(position) is not int or position < 0 or not isinstance(row_id, str):
            raise ValueError("not a cursor this api gave")
        return position, str(UUID(row_id))
    except (ValueError, TypeError, binascii.Error, UnicodeDecodeError) as error:
        raise ApiError(Code.invalid_input, "That cursor is not valid.") from error


def _page[T](
    rows: Sequence[T], limit: int, cursor: str | None, id_of: Callable[[T], str]
) -> tuple[list[T], str | None]:
    """``limit`` rows after the cursor, and the next cursor. The cursor carries the
    last row's id and its place in the list: the page goes on after that row while
    it is listed, and from its old place once it is gone (eaten, put away or
    deleted), where the row that followed it now stands."""
    start = 0
    if cursor is not None:
        position, after = _read_cursor(cursor)
        index = next((i for i, row in enumerate(rows) if id_of(row) == after), None)
        start = index + 1 if index is not None else min(position, len(rows))
    page = list(rows[start : start + limit])
    more = start + limit < len(rows)
    return page, (
        _cursor_at(start + len(page) - 1, id_of(page[-1])) if more and page else None
    )


_LIMIT = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT)


def _item(item: service.Item) -> FridgeItemOut:
    return FridgeItemOut(
        id=item.id,
        location_id=item.location_id,
        kind=item.kind,
        display_name=item.display_name,
        amount=item.amount,
        unit=item.unit,
        food_id=item.food_id,
        expires_on=item.expires_on,
    )


def _shortfall(applied: service.Applied) -> ShortfallOut | None:
    short = applied.shortfall
    return None if short is None else ShortfallOut(amount=short.amount, unit=short.unit)


def _line(line: service.Line) -> GroceryLineOut:
    return GroceryLineOut(
        id=line.id,
        store_id=line.store_id,
        section_id=line.section_id,
        kind=line.kind,
        display_name=line.display_name,
        amount=line.amount,
        unit=line.unit,
        food_id=line.food_id,
        checked=line.checked,
        source=line.source,
        source_fridge_item_id=line.source_fridge_item_id,
        note=line.note,
    )


def _str(value: UUID | None) -> str | None:
    return None if value is None else str(value)


# ---- the rows the Kitchen pages read whole


async def read_fridge_rows(found: Viewer, tx: Tx) -> FridgeRows:
    household_id = _household(found)
    locations = await service.list_locations(tx, household_id)
    items = await service.list_items(tx, household_id)
    return FridgeRows(
        today=await service.household_today(found.actor, household_id),
        locations=[FridgeLocationRow.model_validate(asdict(x)) for x in locations],
        items=[FridgeItemRow.model_validate(asdict(x)) for x in items],
    )


async def read_grocery_rows(found: Viewer, tx: Tx) -> GroceryRows:
    household_id = _household(found)
    stores = await service.list_stores(tx, household_id)
    sections = await service.all_sections(tx, stores)
    lines = await service.list_lines(tx, household_id)
    prefs = await service.preferences(tx, household_id)
    return GroceryRows(
        stores=[GroceryStoreRow.model_validate(asdict(x)) for x in stores],
        sections=[GrocerySectionRow.model_validate(asdict(x)) for x in sections],
        lines=[GroceryLineRow.model_validate(asdict(x)) for x in lines],
        preferences=GroceryPreferencesRow.model_validate(asdict(prefs)),
    )


@router.get(
    "/fridge-rows",
    operation_id="kitchen_list_fridge_rows",
    summary="The household's day, its places and every fridge item, as stored",
    responses=problem_responses(*_ERRORS),
)
async def list_fridge_rows(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FridgeRows:
    async with run(found.actor) as tx:
        return await read_fridge_rows(found, tx)


@router.get(
    "/grocery-rows",
    operation_id="kitchen_list_grocery_rows",
    summary="The stores, their sections, every grocery line and the preferences",
    responses=problem_responses(*_ERRORS),
)
async def list_grocery_rows(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> GroceryRows:
    async with run(found.actor) as tx:
        return await read_grocery_rows(found, tx)


# ---- the fridge


@router.get(
    "/fridge-locations",
    operation_id="kitchen_list_fridge_locations",
    summary="The household's places, in their order",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def list_fridge_locations(
    limit: int = _LIMIT,
    cursor: str | None = None,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FridgeLocationList:
    async with run(found.actor) as tx:
        locations = await service.list_locations(tx, _household(found))
    page, next_cursor = _page(locations, limit, cursor, lambda loc: loc.id)
    return FridgeLocationList(
        locations=[
            FridgeLocationOut(id=loc.id, name=loc.name, sort_order=loc.sort_order)
            for loc in page
        ],
        next_cursor=next_cursor,
    )


@router.post(
    "/fridge-locations",
    operation_id="kitchen_create_fridge_location",
    summary="Add a place (owner or admin)",
    status_code=201,
    responses=problem_responses(*_ERRORS, Code.forbidden, Code.invalid_input),
)
async def create_fridge_location(
    body: FridgeLocationCreate,
    found: Viewer = _PLACES_MANAGER,
) -> FridgeLocationOut:
    loc = await service.add_location(found.actor, _household(found), body.name)
    return FridgeLocationOut(id=loc.id, name=loc.name, sort_order=loc.sort_order)


@router.delete(
    "/fridge-locations/{location_id}",
    operation_id="kitchen_delete_fridge_location",
    summary="Remove a place and its items (each through the ledger)",
    status_code=204,
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def delete_fridge_location(
    location_id: UUID,
    found: Viewer = _PLACES_MANAGER,
) -> Response:
    if not await service.remove_location(
        found.actor, _household(found), str(location_id), found.user_id
    ):
        raise ApiError(Code.not_found)
    return Response(status_code=204)


@router.get(
    "/fridge-items",
    operation_id="kitchen_list_fridge_items",
    summary="What is in the house, place by place, with expiry notices",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def list_fridge_items(
    limit: int = _LIMIT,
    cursor: str | None = None,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FridgeItemList:
    _text, fridge = await service.get_fridge(found.actor, _household(found))
    items: list[dict[str, Any]] = [
        {**item, "food_id": None}
        for place in fridge["locations"]
        for item in place["items"]
    ]
    async with run(found.actor) as tx:
        food_of = {
            i.id: i.food_id for i in await service.list_items(tx, _household(found))
        }
    for item in items:
        item["food_id"] = food_of.get(item["id"])
    page, next_cursor = _page(items, limit, cursor, lambda i: str(i["id"]))
    return FridgeItemList(
        items=[FridgeItemView.model_validate(i) for i in page], next_cursor=next_cursor
    )


@router.post(
    "/fridge-items",
    operation_id="kitchen_create_fridge_item",
    summary="Put an amount of a food or supply in a place, through the ledger",
    status_code=201,
    responses=problem_responses(
        *_ERRORS,
        Code.invalid_input,
        Code.conflict,
        Code.forbidden,
        Code.needs_macros,
    ),
)
async def create_fridge_item(
    body: FridgeItemCreate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FridgeItemOut:
    """A name like a catalog food's is 409 ``conflict`` with the foods it may be
    in ``detail``: send the ``food_id`` meant, or ``new_food`` to make a new one."""
    household_id = _household(found)
    foods.require_food_edit_for_macros(found.user_id, found.role, body.macros)
    try:
        added = await service.add_to_fridge(
            found.actor,
            household_id,
            location_id=str(body.location_id),
            kind=body.kind,
            amount=body.amount,
            name=body.name,
            unit=body.unit,
            food_id=_str(body.food_id),
            barcode=body.barcode,
            on_similar="create" if body.new_food else "ask",
            macros=body.macros,
            actor_user_id=found.user_id,
        )
    except foods.SimilarFoodsError as err:
        raise ApiError(
            Code.conflict, str(err), similar=foods.similar_foods_wire(err.entries)
        ) from err
    if body.remember_alias and body.food_id is not None and body.kind != "supply":
        await service.remember_alias(
            found.actor, household_id, str(body.food_id), body.remember_alias
        )
    return _item(added)


async def _require_item(found: Viewer, item_id: UUID) -> service.Item:
    item = await service.get_item(found.actor, _household(found), str(item_id))
    if item is None:
        raise ApiError(Code.not_found)
    return item


@router.patch(
    "/fridge-items/{item_id}",
    operation_id="kitchen_update_fridge_item",
    summary="Set an item's amount (recorded as an adjustment) or move it",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def update_fridge_item(
    item_id: UUID,
    body: FridgeItemUpdate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FridgeItemOut:
    await _require_item(found, item_id)
    expiry_sent = "expires_on" in body.model_fields_set
    if body.amount is None and body.location_id is None and not expiry_sent:
        raise ApiError(
            Code.invalid_input, "Pass amount, location_id and/or expires_on."
        )
    if body.amount is not None or body.location_id is not None:
        await service.change_item(
            found.actor,
            _household(found),
            str(item_id),
            amount=body.amount,
            unit=body.unit,
            location_id=_str(body.location_id),
            actor_user_id=found.user_id,
        )
    if expiry_sent:
        await service.set_item_expiry(
            found.actor,
            _household(found),
            str(item_id),
            (body.expires_on or "").strip() or None,
        )
    return _item(await _require_item(found, item_id))


@router.delete(
    "/fridge-items/{item_id}",
    operation_id="kitchen_delete_fridge_item",
    summary="Take the whole item out, through the ledger",
    status_code=204,
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def delete_fridge_item(
    item_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Response:
    removed = await service.delete_item(
        found.actor, _household(found), str(item_id), found.user_id
    )
    if not removed:
        raise ApiError(Code.not_found)
    return Response(status_code=204)


@router.post(
    "/fridge-items/{item_id}/eat",
    operation_id="kitchen_eat_fridge_item",
    summary="Eat some of an item (all of it by default) and log the meal",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def eat_fridge_item(
    item_id: UUID,
    body: FridgeItemEat,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FridgeItemEaten:
    await _require_item(found, item_id)
    household_id = _household(found)
    eaten = await service.eat(
        found.actor,
        household_id,
        found.user_id,
        str(item_id),
        body.amount,
        body.meal_type,
    )
    left = await service.get_item(found.actor, household_id, str(item_id))
    return FridgeItemEaten(
        item=None if left is None else _item(left),
        meal_id=eaten.meal_id,
        shortfall=None
        if eaten.shortfall is None
        else ShortfallOut.model_validate(eaten.shortfall),
        unknown=eaten.unknown,
    )


@router.post(
    "/fridge-items/{item_id}/freeze",
    operation_id="kitchen_freeze_fridge_item",
    summary="Move an item to the freezer with a new expiry",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def freeze_fridge_item(
    item_id: UUID,
    body: FridgeItemFreeze,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FridgeItemOut:
    await _require_item(found, item_id)
    return _item(
        await service.freeze_item(
            found.actor, _household(found), str(item_id), body.expires_on
        )
    )


@router.post(
    "/fridge-items/{item_id}/grocery-lines",
    operation_id="kitchen_add_fridge_item_grocery_lines",
    summary="Put the item's plain food on the grocery list, unless it is there",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def add_fridge_item_grocery_lines(
    item_id: UUID,
    response: Response,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FridgeItemToGrocery:
    await _require_item(found, item_id)
    done = await service.add_item_to_grocery(
        found.actor, _household(found), str(item_id)
    )
    response.status_code = 201 if done.added else 200
    return FridgeItemToGrocery(added=done.added, line=_line(done.line))


@router.post(
    "/fridge-items/{item_id}/discard",
    operation_id="kitchen_discard_fridge_item",
    summary="Toss some of an item (all of it by default), through the ledger",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def discard_fridge_item(
    item_id: UUID,
    body: FridgeItemDiscard | None = None,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FridgeItemDiscarded:
    await _require_item(found, item_id)
    tossed, left = await service.discard(
        found.actor,
        _household(found),
        str(item_id),
        body.amount if body else None,
        found.user_id,
    )
    return FridgeItemDiscarded(
        item=None if left is None else _item(left), shortfall=_shortfall(tossed)
    )


# ---- the grocery list


@router.get(
    "/grocery-lines",
    operation_id="kitchen_list_grocery_lines",
    summary="The grocery list, store by store and section by section",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def list_grocery_lines(
    limit: int = _LIMIT,
    cursor: str | None = None,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> GroceryLineList:
    _text, listed = await service.list_grocery(found.actor, _household(found))
    lines: list[dict[str, Any]] = [
        line
        for store in listed["stores"]
        for section in store["sections"]
        for line in section["lines"]
    ]
    page, next_cursor = _page(lines, limit, cursor, lambda x: str(x["id"]))
    return GroceryLineList(
        lines=[GroceryLineView.model_validate(x) for x in page], next_cursor=next_cursor
    )


@router.post(
    "/grocery-lines",
    operation_id="kitchen_create_grocery_line",
    summary="Put a food or supply on the list, at its store and section",
    status_code=201,
    responses=problem_responses(
        *_ERRORS,
        Code.invalid_input,
        Code.conflict,
        Code.forbidden,
        Code.needs_macros,
    ),
)
async def create_grocery_line(
    body: GroceryLineCreate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> GroceryLineOut:
    """A name like a catalog food's is 409 ``conflict``, as for a fridge item, with
    the foods it may be in ``similar``. With ``check_allergens``, a food that may
    hold a member's allergen is 409 too, with ``allergen_notices``."""
    household_id = _household(found)
    foods.require_food_edit_for_macros(found.user_id, found.role, body.macros)
    if body.check_allergens and body.kind == "food":
        preview = await service.allergen_preview(
            found.actor,
            household_id,
            food_id=_str(body.food_id),
            barcode=body.barcode,
            name=body.name or "",
        )
        if preview.notices:
            raise ApiError(
                Code.conflict,
                "That food may hold a member's allergen.",
                allergen_notices=[service.notice_out(n) for n in preview.notices],
                food_name=preview.food_name,
            )
    try:
        added = await service.add_line(
            found.actor,
            household_id,
            kind=body.kind,
            store_id=_str(body.store_id),
            section_id=_str(body.section_id),
            amount=body.amount,
            unit=body.unit if body.kind == "food" else (body.unit or ""),
            name=body.name or "",
            barcode=body.barcode,
            food_id=_str(body.food_id),
            on_similar="create" if body.new_food else "ask",
            check_numbers=True,
            macros=body.macros,
        )
    except foods.SimilarFoodsError as err:
        raise ApiError(
            Code.conflict, str(err), similar=foods.similar_foods_wire(err.entries)
        ) from err
    if body.remember_alias and body.food_id is not None and body.kind == "food":
        await service.remember_alias(
            found.actor, household_id, str(body.food_id), body.remember_alias
        )
    return _line(added.line)


@router.patch(
    "/grocery-lines/{line_id}",
    operation_id="kitchen_update_grocery_line",
    summary="Tick a line off or back on, or change its amount, note or place",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def update_grocery_line(
    line_id: UUID,
    body: GroceryLineUpdate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> GroceryLineOut:
    household_id = _household(found)
    sent = body.model_fields_set - {"checked"}
    line: service.Line | None = None
    # Nothing sent at all is the edit's own refusal ("Nothing to change: …"),
    # after the line is found, as the web's line sheet answered.
    if sent or body.checked is None:
        line = await service.edit_line(
            found.actor,
            household_id,
            str(line_id),
            amount=body.amount,
            unit=body.unit,
            note=body.note if "note" in sent else service.UNSET,
            store_id=_str(body.store_id),
            section=body.section,
        )
        if line is None:
            raise ApiError(Code.not_found)
    if body.checked is not None:
        line = await service.check_line(
            found.actor, household_id, str(line_id), body.checked
        )
    if line is None:
        raise ApiError(Code.not_found)
    return _line(line)


@router.delete(
    "/grocery-lines/{line_id}",
    operation_id="kitchen_delete_grocery_line",
    summary="Take a line off the list",
    status_code=204,
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def delete_grocery_line(
    line_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Response:
    if not await service.delete_line(found.actor, _household(found), str(line_id)):
        raise ApiError(Code.not_found)
    return Response(status_code=204)


@router.post(
    "/grocery-lines/clear-checked",
    operation_id="kitchen_clear_checked_grocery_lines",
    summary="Take every ticked line off the list",
    responses=problem_responses(*_ERRORS),
)
async def clear_checked_grocery_lines(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> GroceryLinesCleared:
    return GroceryLinesCleared(
        deleted=await service.clear_checked(found.actor, _household(found))
    )


def _put_away_out(done: Sequence[service.PutAway]) -> PutAwayOut:
    return PutAwayOut(
        put_away=[
            PutAwayDone(
                line_id=row.line.id,
                display_name=row.line.display_name,
                fridge_item_id=row.fridge_item_id,
                product_food_id=row.product_food_id,
            )
            for row in done
        ],
        failed=[],
    )


async def _put_away(
    found: Viewer,
    line_ids: Sequence[str],
    location_id: UUID | None,
    choices: dict[str, service.LineChoice],
) -> PutAwayOut:
    household_id = _household(found)
    try:
        done = await service.put_away_lines(
            found.actor,
            household_id,
            line_ids,
            location_id=_str(location_id),
            choices=choices,
            restocked_on=await service.household_today(found.actor, household_id),
            actor_user_id=found.user_id,
        )
    except service.NotedGroceryLineAmountRequiredError as err:
        # ``amount_required``: a "to taste" line needs the amount bought (the web
        # asks for it in its own words).
        raise ApiError(Code.invalid_input, err.detail, amount_required=True) from err
    return _put_away_out(done)


def _choice(
    location_id: UUID | None,
    product_food_id: UUID | None,
    amount: float | None,
    unit: str | None,
    expires_on: str | EllipsisType | None = ...,
) -> service.LineChoice:
    return service.LineChoice(
        location_id=_str(location_id),
        expires_on=expires_on,
        product_food_id=_str(product_food_id),
        amount=None if amount is None else (amount, unit),
    )


@router.post(
    "/grocery-lines/put-away",
    operation_id="kitchen_put_away_grocery_lines",
    summary="Put lines away into the fridge together, all or nothing",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def put_away_grocery_lines(
    body: PutAwayMany,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> PutAwayOut:
    """As the web's put-away sheet: every line is checked before anything is
    written, and a line that cannot be put away (unknown, "to taste" with no
    amount, an unknown place or product) is 422 with nothing written."""
    choices = {
        str(c.line_id): _choice(
            c.location_id,
            c.product_food_id,
            c.amount,
            c.unit,
            c.expires_on if "expires_on" in c.model_fields_set else ...,
        )
        for c in body.lines
    }
    return await _put_away(
        found, [str(i) for i in body.line_ids], body.location_id, choices
    )


@router.post(
    "/grocery-lines/{line_id}/put-away",
    operation_id="kitchen_put_away_grocery_line",
    summary="Put one line away, with the product and amount bought",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def put_away_grocery_line(
    line_id: UUID,
    body: PutAwayOne,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> PutAwayOut:
    """A line the household does not hold is 404; one that cannot be put away is
    422 with the reason in ``detail``, and nothing is written."""
    one = str(line_id)
    if await service.get_line(found.actor, _household(found), one) is None:
        raise ApiError(Code.not_found)
    return await _put_away(
        found,
        [one],
        body.location_id,
        {one: _choice(None, body.product_food_id, body.amount, body.unit)},
    )


# ---- stores


async def _stores(found: Viewer) -> tuple[dict[str, Any], list[StoreOut]]:
    _text, listed = await service.list_all(found.actor, _household(found))
    return listed, [StoreOut.model_validate(s) for s in listed["stores"]]


@router.get(
    "/stores",
    operation_id="kitchen_list_stores",
    summary="The household's stores in order, with their sections",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def list_stores(
    limit: int = _LIMIT,
    cursor: str | None = None,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> StoreList:
    listed, stores = await _stores(found)
    page, next_cursor = _page(stores, limit, cursor, lambda s: s.id)
    return StoreList(
        default_store_id=listed["default_store_id"],
        use_usual_store=listed["use_usual_store"],
        stores=page,
        next_cursor=next_cursor,
    )


@router.get(
    "/stores/{store_id}",
    operation_id="kitchen_get_store",
    summary="One store with its sections",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def get_store(
    store_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> StoreOut:
    _listed, stores = await _stores(found)
    store = next((s for s in stores if s.id == str(store_id)), None)
    if store is None:
        raise ApiError(Code.not_found)
    return store


@router.post(
    "/stores",
    operation_id="kitchen_create_store",
    summary="Add a store with its sections (owner or admin)",
    status_code=201,
    responses=problem_responses(*_ERRORS, Code.forbidden, Code.invalid_input),
)
async def create_store(
    body: StoreCreate,
    found: Viewer = _STORES_MANAGER,
) -> StoreOut:
    store, _sections = await service.create_store(
        found.actor, _household(found), body.name, body.sections
    )
    _listed, stores = await _stores(found)
    return next(s for s in stores if s.id == store.id)


# The store pages' forms (Settings > Household > Stores), owner or admin. A refusal
# is a 422 with the sentence the page shows.


@router.post(
    "/stores/reorder",
    operation_id="kitchen_reorder_stores",
    summary="Put the stores in a new order, or move one a step (owner or admin)",
    status_code=204,
    responses=problem_responses(*_ERRORS, Code.forbidden, Code.invalid_input),
)
async def reorder_stores(body: OrderChange, found: Viewer = _STORES_MANAGER) -> None:
    await service.reorder_stores(found.actor, _household(found), body.order, body.move)


@router.patch(
    "/stores/{store_id}",
    operation_id="kitchen_update_store",
    summary="Rename a store (owner or admin)",
    responses=problem_responses(*_ERRORS, Code.forbidden, Code.invalid_input),
)
async def update_store(
    store_id: UUID, body: StoreRename, found: Viewer = _STORES_MANAGER
) -> GroceryStoreRow:
    store = await service.rename_store(
        found.actor, _household(found), str(store_id), body.name
    )
    return GroceryStoreRow.model_validate(asdict(store))


@router.delete(
    "/stores/{store_id}",
    operation_id="kitchen_delete_store",
    summary="Delete a store; its lines move to another store or go with it",
    status_code=204,
    responses=problem_responses(*_ERRORS, Code.forbidden, Code.invalid_input),
)
async def delete_store(
    store_id: UUID,
    lines: int | None = Query(
        default=None, description="The line count the person was shown."
    ),
    mode: str | None = Query(
        default=None, description="What happens to the lines: move or delete."
    ),
    move_to: str | None = None,
    found: Viewer = _STORES_MANAGER,
) -> None:
    await service.remove_store(
        found.actor,
        _household(found),
        str(store_id),
        shown_lines=lines,
        mode=mode,
        move_to=move_to,
    )


@router.patch(
    "/store-preferences",
    operation_id="kitchen_update_store_preferences",
    summary="The default store and whether a food's usual store comes first",
    responses=problem_responses(*_ERRORS, Code.forbidden, Code.invalid_input),
)
async def update_store_preferences(
    body: StorePreferencesUpdate, found: Viewer = _STORES_MANAGER
) -> GroceryPreferencesRow:
    kwargs: dict[str, Any] = {"use_usual_store": body.use_usual_store}
    if "default_store_id" in body.model_fields_set:
        kwargs["default_store_id"] = body.default_store_id
    prefs = await service.save_store_preferences(
        found.actor, _household(found), **kwargs
    )
    return GroceryPreferencesRow(
        default_store_id=prefs.default_store_id,
        use_usual_store=prefs.use_usual_store,
    )


@router.post(
    "/stores/{store_id}/sections",
    operation_id="kitchen_create_store_section",
    summary="Add a section to a store, just before Other (owner or admin)",
    status_code=201,
    responses=problem_responses(*_ERRORS, Code.forbidden, Code.invalid_input),
)
async def create_store_section(
    store_id: UUID, body: StoreSectionCreate, found: Viewer = _STORES_MANAGER
) -> GrocerySectionRow:
    section = await service.create_store_section(
        found.actor, _household(found), str(store_id), body.name
    )
    return GrocerySectionRow.model_validate(asdict(section))


@router.post(
    "/stores/{store_id}/sections/reorder",
    operation_id="kitchen_reorder_store_sections",
    summary="Put a store's visible sections in a new order, or move one a step",
    status_code=204,
    responses=problem_responses(*_ERRORS, Code.forbidden, Code.invalid_input),
)
async def reorder_store_sections(
    store_id: UUID, body: OrderChange, found: Viewer = _STORES_MANAGER
) -> None:
    await service.reorder_store_sections(
        found.actor, _household(found), str(store_id), body.order, body.move
    )


@router.patch(
    "/stores/{store_id}/sections/{section_id}",
    operation_id="kitchen_update_store_section",
    summary="Rename, hide or show one of a store's sections (owner or admin)",
    responses=problem_responses(*_ERRORS, Code.forbidden, Code.invalid_input),
)
async def update_store_section(
    store_id: UUID,
    section_id: UUID,
    body: StoreSectionUpdate,
    found: Viewer = _STORES_MANAGER,
) -> GrocerySectionRow:
    section = await service.edit_store_section(
        found.actor,
        _household(found),
        str(store_id),
        str(section_id),
        name=body.name,
        hidden=body.hidden,
    )
    return GrocerySectionRow.model_validate(asdict(section))
