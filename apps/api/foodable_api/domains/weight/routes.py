"""``/api/v1/weight``: the signed-in person's weigh-ins (the log sheet and Today)."""

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response

from foodable_api.core.auth.viewer import Viewer, member_viewer
from foodable_api.core.db import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from foodable_api.core.errors import ApiError, Code, problem_responses
from foodable_api.domains.profile import service as profile
from foodable_api.domains.weight import service
from foodable_api.domains.weight.schemas import (
    WeightCreate,
    WeightEntry,
    WeightList,
    WeightUpdate,
)

router = APIRouter(prefix="/api/v1/weight", tags=["weight"])

_ERRORS = (Code.unauthenticated, Code.no_household)


@router.get(
    "/entries",
    operation_id="weight_list_entries",
    summary="Weigh-ins for one local day (today by default) or a range of days",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def list_entries(
    date: str | None = None,
    start: str | None = Query(default=None, alias="from"),
    end: str | None = Query(default=None, alias="to"),
    limit: int = Query(default=DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    cursor: str | None = None,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> WeightList:
    tz = await profile.user_timezone(found.actor, found.user_id)
    first, last, _ = profile.resolve_date_window(
        date, start, end, profile.today_in_tz(tz)
    )
    page = await service.entries_page(
        found.actor, found.user_id, first, last, tz, limit=limit, cursor=cursor
    )
    return WeightList(
        start=first,
        end=last,
        unit=await service.display_unit(found.actor, found.user_id),
        entries=[WeightEntry.model_validate(e) for e in page.entries],
        next_cursor=page.next_cursor,
    )


@router.post(
    "/entries",
    operation_id="weight_create_entry",
    summary="Log a weigh-in for the signed-in person",
    status_code=201,
    responses={
        200: {
            "description": "Already logged: an idempotent replay found this entry",
            "model": WeightEntry,
        },
        **problem_responses(*_ERRORS, Code.invalid_input),
    },
)
async def create_entry(
    body: WeightCreate,
    response: Response,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> WeightEntry:
    iso, _ = await profile.resolve_write_timestamp(
        found.actor, found.user_id, body.logged_at
    )
    unit = await service.write_unit(found.actor, found.user_id, body.unit)
    weight_g = service.assert_plausible(service.to_grams(body.weight, unit), unit)
    logged = await service.insert_weight(
        found.actor, found.user_id, weight_g, iso, body.notes, body.idempotency_key
    )
    if logged.deduplicated:
        response.status_code = 200
    return WeightEntry.model_validate(logged.entry)


@router.patch(
    "/entries/{entry_id}",
    operation_id="weight_update_entry",
    summary="Change one of the signed-in person's weigh-ins",
    responses=problem_responses(*_ERRORS, Code.invalid_input, Code.not_found),
)
async def update_entry(
    entry_id: UUID,
    body: WeightUpdate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> WeightEntry:
    iso, _ = await profile.resolve_write_timestamp(
        found.actor, found.user_id, body.logged_at
    )
    patch: dict[str, Any] = {}
    if body.weight is not None:
        unit = await service.write_unit(found.actor, found.user_id, body.unit)
        patch["weight_g"] = service.assert_plausible(
            service.to_grams(body.weight, unit), unit
        )
    if iso is not None:
        patch["logged_at"] = iso
    if "notes" in body.model_fields_set:
        patch["notes"] = body.notes
    entry = await service.update_weight(
        found.actor, found.user_id, str(entry_id), patch
    )
    return WeightEntry.model_validate(entry)


@router.delete(
    "/entries/{entry_id}",
    operation_id="weight_delete_entry",
    summary="Delete one of the signed-in person's weigh-ins",
    status_code=204,
    responses=problem_responses(*_ERRORS, Code.invalid_input, Code.not_found),
)
async def delete_entry(
    entry_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Response:
    if not await service.delete_weight(found.actor, found.user_id, str(entry_id)):
        raise ApiError(Code.not_found, f"No weight entry found with id {entry_id}.")
    return Response(status_code=204)
