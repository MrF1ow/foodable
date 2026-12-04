"""``/api/v1/water``: the signed-in person's water (the log sheet and Today)."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response

from foodable_api.core.auth.viewer import Viewer, member_viewer
from foodable_api.core.db import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from foodable_api.core.errors import (
    ApiError,
    Code,
    placeable_days,
    problem_responses,
)
from foodable_api.domains.profile import service as profile
from foodable_api.domains.water import service
from foodable_api.domains.water.schemas import (
    WaterCreate,
    WaterDay,
    WaterEntry,
)

router = APIRouter(prefix="/api/v1/water", tags=["water"])

_ERRORS = (Code.unauthenticated, Code.no_household)


@router.get(
    "/entries",
    operation_id="water_list_entries",
    summary="Water for one local day (today by default) or a range of days",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def list_entries(
    date: str | None = None,
    start: str | None = Query(default=None, alias="from"),
    end: str | None = Query(default=None, alias="to"),
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    cursor: str | None = None,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> WaterDay:
    tz = await profile.user_timezone(found.actor, found.user_id)
    first, last, _ = profile.resolve_date_window(
        date, start, end, profile.today_in_tz(tz)
    )
    with placeable_days():
        page = await service.entries_page(
            found.actor, found.user_id, first, last, tz, limit=limit, cursor=cursor
        )
    return WaterDay(
        start=first,
        end=last,
        total_ml=page.total_ml,
        entries=[WaterEntry.model_validate(e) for e in page.entries],
        next_cursor=page.next_cursor,
    )


@router.post(
    "/entries",
    operation_id="water_create_entry",
    summary="Log water for the signed-in person",
    status_code=201,
    responses={
        200: {
            "description": "Already logged: an idempotent replay found this entry",
            "model": WaterEntry,
        },
        **problem_responses(*_ERRORS, Code.invalid_input),
    },
)
async def create_entry(
    body: WaterCreate,
    response: Response,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> WaterEntry:
    iso, _ = await profile.resolve_write_timestamp(
        found.actor, found.user_id, body.logged_at
    )
    logged = await service.insert_water(
        found.actor,
        found.user_id,
        body.amount_ml,
        iso,
        body.notes,
        body.idempotency_key,
    )
    if logged.deduplicated:
        response.status_code = 200
    return WaterEntry.model_validate(logged.entry)


@router.delete(
    "/entries/{entry_id}",
    operation_id="water_delete_entry",
    summary="Delete one of the signed-in person's water entries",
    status_code=204,
    responses=problem_responses(*_ERRORS, Code.invalid_input, Code.not_found),
)
async def delete_entry(
    entry_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Response:
    if not await service.delete_water(found.actor, found.user_id, str(entry_id)):
        raise ApiError(Code.not_found, f"No water entry found with id {entry_id}.")
    return Response(status_code=204)
