"""``/api/v1/foods``: the household catalog, product scores and the Usuals list
(what the web's product pages, ``/api/foods/search`` and Usuals read and write)."""

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from foodable_api.core import food_source
from foodable_api.core.auth.viewer import Viewer, member_viewer
from foodable_api.core.db import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    decode_cursor,
    encode_cursor,
    run,
)
from foodable_api.core.dismissals import dismissed_key_set, list_for_household
from foodable_api.core.errors import ApiError, Code, problem_responses
from foodable_api.core.js_text import js_trim
from foodable_api.core.notify import NotifyQueue, notifier_for
from foodable_api.domains.foods import service
from foodable_api.domains.foods.repository import FoodsStore
from foodable_api.domains.foods.schemas import (
    FoodDetailOut,
    FoodList,
    FoodMatches,
    FoodOut,
    ProductScoreOut,
    UsualList,
    UsualProductSet,
)
from foodable_api.domains.household import service as household
from foodable_api.domains.kitchen import service as kitchen
from foodable_api.domains.profile import service as profile

router = APIRouter(prefix="/api/v1/foods", tags=["foods"])

_ERRORS = (Code.unauthenticated, Code.no_household)


def _household(found: Viewer) -> str:
    return str(found.household_id)


async def _require_food(found: Viewer, food_id: UUID) -> None:
    """404 ``not_found`` unless the path names a live food of the viewer's household:
    an unknown id, an archived food and another household's food alike (row level
    security hides the last). The tools keep TS's "Unknown food." text."""
    async with run(found.actor) as tx:
        row = await FoodsStore(tx).get_food(_household(found), str(food_id))
    if row is None or row["archived_at"] is not None:
        raise ApiError(Code.not_found)


@router.get(
    "/foods",
    operation_id="foods_list_foods",
    summary="The household's live foods and products, a page at a time",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def list_foods(
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    cursor: str | None = None,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FoodList:
    try:
        after = decode_cursor(cursor) if cursor is not None else None
    except ValueError as error:
        raise ApiError(Code.invalid_input, "That cursor is not valid.") from error
    household_id = _household(found)
    async with run(found.actor) as tx:
        store = FoodsStore(tx)
        rows = await store.foods_page(household_id, limit + 1, after)
        foods = [service.food_from_row(r) for r in rows[:limit]]
        payloads = [
            await service.food_payload_of(store, household_id, food) for food in foods
        ]
    next_cursor = (
        encode_cursor(str(rows[limit - 1]["created_at"]), foods[-1].id)
        if len(rows) > limit
        else None
    )
    return FoodList(
        foods=[FoodOut.model_validate(p) for p in payloads], next_cursor=next_cursor
    )


@router.get(
    "/matches",
    operation_id="foods_list_matches",
    summary="Household foods matching the words, then Open Food Facts hits",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def list_matches(
    q: str = "",
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FoodMatches:
    query = js_trim(q)
    if not query:
        return FoodMatches(foods=[])
    household_id = _household(found)
    off_hits: list[dict[str, Any]] = []
    try:
        # No household names, as the web's ``/api/foods/search`` passes none: the
        # hits keep Open Food Facts' order (only the search_food tool re-ranks them).
        off_hits = await food_source.search_foods_by_name(
            query, [], household_id, food_source.Notice()
        )
    except Exception:
        off_hits = []
    async with run(found.actor) as tx:
        foods = await service.search_food_catalog(
            FoodsStore(tx), household_id, query, off_hits
        )
    return FoodMatches(foods=foods)


@router.get(
    "/foods/{food_id}",
    operation_id="foods_get_food",
    summary="One catalog food with its products and effective nutrition",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def get_food(
    food_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FoodDetailOut:
    await _require_food(found, food_id)
    household_id = _household(found)
    async with run(found.actor) as tx:
        store = FoodsStore(tx)
        dismissed = dismissed_key_set(await list_for_household(tx, household_id))
        payload = await service.get_food_payload(
            store, household_id, str(food_id), dismissed
        )
    return FoodDetailOut.model_validate(payload)


async def _shows_alcohol(found: Viewer) -> bool:
    return profile.alcohol_enabled_of(
        await profile.get_profile(found.actor, found.user_id)
    )


@router.get(
    "/foods/{food_id}/score",
    operation_id="foods_get_score",
    summary="The product's score with the viewer's weights, and each member's check",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def get_score(
    food_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> ProductScoreOut:
    await _require_food(found, food_id)
    out = await service.rate_product(
        found.actor,
        _household(found),
        food_id=str(food_id),
        barcode=None,
        score_for=found.user_id,
        only_member=None,
        shows_alcohol=await _shows_alcohol(found),
    )
    return ProductScoreOut.model_validate(out)


@router.get(
    "/barcodes/{barcode}/score",
    operation_id="foods_get_barcode_score",
    summary="Score a barcode: the household food filed under it, else Open Food Facts",
    responses=problem_responses(*_ERRORS, Code.invalid_input, Code.lookup_failed),
)
async def get_barcode_score(
    barcode: str,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> ProductScoreOut:
    """A barcode no household food holds asks Open Food Facts; when that lookup
    fails (down, busy, a non-2xx answer) the answer is 502 ``lookup_failed`` with the
    failure's words in ``detail``, which the web's barcode page shows."""
    try:
        out = await service.rate_product(
            found.actor,
            _household(found),
            food_id=None,
            barcode=barcode,
            score_for=found.user_id,
            only_member=None,
            shows_alcohol=await _shows_alcohol(found),
        )
    except food_source.OffLookupError as error:
        raise ApiError(Code.lookup_failed, str(error)) from error
    return ProductScoreOut.model_validate(out)


@router.put(
    "/foods/{food_id}/usual-product",
    operation_id="foods_set_usual_product",
    summary="Make a product the food's usual one, or clear it",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def set_usual_product(
    food_id: UUID,
    body: UsualProductSet,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FoodOut:
    await _require_food(found, food_id)
    product_id = None if body.product_id is None else str(body.product_id)
    household_id = _household(found)
    given = body.model_fields_set
    purchase = None
    if "usual_store_id" in given or "usual_amount" in given:
        purchase = service.UsualPurchase()
        if "usual_store_id" in given:
            purchase.usual_store_id = body.usual_store_id
        if "usual_amount" in given:
            amount = body.usual_amount
            purchase.usual_amount = (
                None if amount is None else (amount.amount, amount.unit)
            )
    queue = NotifyQueue(notifier_for(found.actor, household_id, found.user_id))
    try:
        async with run(found.actor) as tx:
            store = FoodsStore(tx)
            saved = await service.set_usual_product(
                store, household_id, str(food_id), product_id, purchase, queue.notify
            )
            if body.restock_when_low is not None:
                saved = await service.set_restock_when_low(
                    store, household_id, str(food_id), body.restock_when_low
                )
            payload = await service.food_payload_of(store, household_id, saved)
    except BaseException:
        queue.discard()
        raise
    await queue.flush()
    return FoodOut.model_validate(payload)


@router.get(
    "/usuals",
    operation_id="foods_list_usuals",
    summary="Every usual with its products, and which are due to restock",
    responses=problem_responses(*_ERRORS),
)
async def list_usuals(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> UsualList:
    household_id = _household(found)
    config = await household.config_wire(found.actor, household_id)
    async with run(found.actor) as tx:
        store = FoodsStore(tx)
        listed = await service.list_foods(store, household_id)
        stock = [
            service.StockRow(
                str(r["kind"]), r["food_id"], float(r["amount"]), str(r["unit"])
            )
            for r in await kitchen.fridge_stock_rows(tx, household_id)
        ]
        stores = {
            str(s["id"]): str(s["name"])
            for s in await kitchen.store_rows(tx, household_id)
        }
        lines = [
            service.ListLine(r["food_id"], bool(r["checked"]))
            for r in await kitchen.grocery_line_food_rows(tx, household_id)
        ]
        dismissed = dismissed_key_set(await list_for_household(tx, household_id))
    weekday = int(config["restock_weekday"])
    today = profile.today_in_tz(str(config["effective_timezone"]))
    return UsualList(
        today=today,
        is_restock_day=service.is_restock_day_on(today, weekday),
        usuals=service.usuals_list(
            listed, stock, stores, lines, dismissed, today, weekday
        ),
    )
