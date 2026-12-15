"""``/api/v1/nutrition``: the signed-in person's meals (the log sheet, a meal's
page) and their day totals. Writes take the one meal write path
(``service.log_meal``), so a meal logged here and one logged by an agent are
alike."""

from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from psycopg import errors as pg_errors

from foodable_api.core import clock
from foodable_api.core.auth.routes import DEFAULT_LIMITER
from foodable_api.core.auth.viewer import Viewer, member_viewer, viewer
from foodable_api.core.client_ip import client_ip, rate_limit_key_for_ip
from foodable_api.core.db import DatabaseError
from foodable_api.core.errors import (
    ApiError,
    Code,
    placeable_days,
    problem_responses,
)
from foodable_api.core.ids import is_pg_uuid
from foodable_api.core.origin import base_url
from foodable_api.core.rate_limit import RateLimiter
from foodable_api.domains.foods import service as foods
from foodable_api.domains.nutrition import service
from foodable_api.domains.nutrition.schemas import (
    DayTotals,
    ExportCounts,
    ExportCreated,
    MealAgain,
    MealCopyYesterday,
    MealCreate,
    MealItemIn,
    MealList,
    MealOut,
    MealsDeleted,
    MealSheetEdit,
    MealUpdate,
    MealWritten,
    NutritionSummary,
)
from foodable_api.domains.profile import service as profile
from foodable_api.domains.weight.service import decode_escape_sequences

router = APIRouter(prefix="/api/v1/nutrition", tags=["nutrition"])

_ERRORS = (Code.unauthenticated, Code.no_household)


def _specs(items: list[MealItemIn] | None) -> list[service.MealItemSpec] | None:
    if not items:
        return None
    return [
        service.MealItemSpec(
            food_id=i.food_id,
            recipe_id=i.recipe_id,
            name=i.name,
            amount=i.amount,
            unit=i.unit,
            portions=i.portions,
            new_food=i.new_food,
        )
        for i in items
    ]


@contextmanager
def _within_columns() -> Generator[None]:
    """A meal whose figures its columns cannot hold (an item amount that makes
    the integer calories overflow, or infinite) or an item id Postgres cannot
    read as a uuid is the caller's input, not a server fault: the write rolls
    back and the answer is ``invalid_input`` with the database's words, as the
    tools say them."""
    try:
        yield
    except DatabaseError as error:
        if isinstance(
            error.__cause__,
            pg_errors.NumericValueOutOfRange
            | pg_errors.CheckViolation
            | pg_errors.InvalidTextRepresentation,
        ):
            raise ApiError(Code.invalid_input, str(error)) from error
        raise


@contextmanager
def _one_of_a_kind() -> Generator[None]:
    """An edit that gives the meal another of the person's meals' idempotency key
    (the same meal at the same time) is refused with the database's words, as the
    web's edit shows them, and nothing is written."""
    try:
        yield
    except DatabaseError as error:
        if isinstance(error.__cause__, pg_errors.UniqueViolation):
            raise ApiError(Code.conflict, str(error)) from error
        raise


def _storable(**texts: str | None) -> None:
    """A meal's description and notes are stored with their escapes decoded
    (``\\u0000`` is a NUL): text that decodes to a NUL is refused as a NUL sent as
    is (``PostgresText``), not left to fail the statement."""
    for name, text in texts.items():
        if text is not None and "\x00" in decode_escape_sequences(text):
            raise ApiError(
                Code.invalid_input, f"{name}: Text cannot hold a NUL character"
            )


def _written(logged: service.Logged) -> MealWritten:
    return MealWritten(
        meal=MealOut.model_validate(logged.meal),
        deduplicated=logged.deduplicated,
        warnings=[n.strip() for n in logged.notes],
        meal_ids=list(logged.meal_ids) or [str(logged.meal["id"])],
        log_batch_id=logged.log_batch_id,
    )


async def _window(
    found: Viewer, date: str | None, start: str | None, end: str | None
) -> tuple[str, str, str]:
    tz = await profile.user_timezone(found.actor, found.user_id)
    first, last, _ = profile.resolve_date_window(
        date, start, end, profile.today_in_tz(tz)
    )
    return first, last, tz


def _household_of(found: Viewer) -> Callable[[], Awaitable[str]]:
    async def household_id() -> str:
        if found.household_id is None:  # member_viewer refuses this first
            raise ApiError(Code.no_household, "No household.")
        return found.household_id

    return household_id


@router.get(
    "/meals",
    operation_id="nutrition_list_meals",
    summary="Meals for one local day (today by default) or a range of days",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def list_meals(
    date: str | None = None,
    start: str | None = Query(default=None, alias="from"),
    end: str | None = Query(default=None, alias="to"),
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> MealList:
    first, last, tz = await _window(found, date, start, end)
    with placeable_days():
        meals = await service.meals_between(found.actor, found.user_id, first, last, tz)
    return MealList(
        start=first, end=last, meals=[MealOut.model_validate(m) for m in meals]
    )


@router.get(
    "/meals/{meal_id}",
    operation_id="nutrition_get_meal",
    summary="One of the signed-in person's meals, with its items",
    responses=problem_responses(*_ERRORS, Code.invalid_input, Code.not_found),
)
async def get_meal(
    meal_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> MealOut:
    meal = await service.get_meal(found.actor, found.user_id, str(meal_id))
    if meal is None:
        raise ApiError(Code.not_found, f"No meal found with id {meal_id}.")
    return MealOut.model_validate(meal)


@router.post(
    "/meals",
    operation_id="nutrition_create_meal",
    summary="Log a meal for the signed-in person",
    status_code=201,
    responses={
        200: {
            "description": "Already logged: an idempotent replay found this meal",
            "model": MealWritten,
        },
        **problem_responses(*_ERRORS, Code.invalid_input),
    },
)
async def create_meal(
    body: MealCreate,
    response: Response,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> MealWritten:
    _storable(description=body.description, notes=body.notes)
    iso, _ = await profile.resolve_write_timestamp(
        found.actor, found.user_id, body.logged_at, allow_future=True
    )
    write = service.MealWrite(
        description=body.description or "",
        meal_type=body.meal_type,
        calories=body.calories,
        protein_g=body.protein_g,
        carbs_g=body.carbs_g,
        fat_g=body.fat_g,
        fiber_g=body.fiber_g,
        sugar_g=body.sugar_g,
        alcohol_g=body.alcohol_g,
        caffeine_mg=body.caffeine_mg,
        logged_at=iso,
        notes=body.notes,
        idempotency_key=body.idempotency_key,
    )
    try:
        with _within_columns():
            logged = await service.log_meal(
                found.actor,
                found.user_id,
                write,
                _specs(body.items),
                _household_of(found),
                "create",
                base_recipe=body.recipe_version == "base",
                through=body.through,
            )
    except foods.SimilarFoodsError as error:  # pragma: no cover - "create" never asks
        raise ApiError(Code.invalid_input, str(error)) from error
    if logged.deduplicated:
        response.status_code = 200
    return _written(logged)


@router.patch(
    "/meals/{meal_id}",
    operation_id="nutrition_update_meal",
    summary="Change one of the signed-in person's meals",
    responses=problem_responses(
        *_ERRORS, Code.invalid_input, Code.not_found, Code.conflict
    ),
)
async def update_meal(
    meal_id: UUID,
    body: MealUpdate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> MealWritten:
    _storable(description=body.description, notes=body.notes)
    iso, _ = await profile.resolve_write_timestamp(
        found.actor, found.user_id, body.logged_at, allow_future=True
    )
    given: dict[str, Any] = {
        k: getattr(body, k)
        for k in ("description", "meal_type", *service.NUTRIENTS, "notes")
        if k in body.model_fields_set
    }
    if iso is not None:
        given["logged_at"] = iso
    with _within_columns(), _one_of_a_kind():
        logged = await service.edit_meal(
            found.actor,
            found.user_id,
            str(meal_id),
            given,
            _specs(body.items),
            _household_of(found),
        )
    return _written(logged)


@router.delete(
    "/meals/{meal_id}",
    operation_id="nutrition_delete_meal",
    summary="Delete one of the signed-in person's meals, or it and the later days of its range",
    status_code=204,
    responses={
        200: {
            "description": (
                "scope=following: the meal and the later meals of its range went"
            ),
            "model": MealsDeleted,
        },
        **problem_responses(*_ERRORS, Code.invalid_input, Code.not_found),
    },
)
async def delete_meal(
    meal_id: UUID,
    scope: Literal["one", "following"] = "one",
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Response:
    """``scope=one`` (the default) deletes the meal and answers 204. ``following``
    deletes the person's meals of the same ``log_batch_id`` on or after the meal's
    day, edited ones included (just this meal when it has no batch), and answers
    200 with how many went and their ids."""
    ids = await service.delete_meal_scoped(
        found.actor, found.user_id, str(meal_id), scope
    )
    if not ids:
        raise ApiError(Code.not_found, f"No meal found with id {meal_id}.")
    if scope == "one":
        return Response(status_code=204)
    return JSONResponse(MealsDeleted(deleted=len(ids), meal_ids=ids).model_dump())


def _inserted(inserted: service.Inserted, response: Response) -> MealWritten:
    if inserted.deduplicated:
        response.status_code = 200
    return _written(service.Logged(inserted.meal, inserted.deduplicated, []))


async def _owned(found: Viewer, meal_id: str) -> service.Row:
    meal = (
        await service.owned_meal(found.actor, found.user_id, meal_id)
        if is_pg_uuid(meal_id)
        else None
    )
    if meal is None:
        raise ApiError(Code.not_found, f"No meal found with id {meal_id}.")
    return meal


@router.post(
    "/meals/{meal_id}/again",
    operation_id="nutrition_log_meal_again",
    summary="Log one of the signed-in person's meals again, from today's catalog",
    status_code=201,
    responses={
        200: {
            "description": "Already logged: this form's key logged it before",
            "model": MealWritten,
        },
        **problem_responses(*_ERRORS, Code.invalid_input, Code.not_found),
    },
)
async def log_meal_again(
    meal_id: str,
    body: MealAgain,
    response: Response,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> MealWritten:
    meal = await _owned(found, meal_id)
    with _within_columns():
        inserted = await service.log_again(
            found.actor,
            found.user_id,
            await _household_of(found)(),
            meal,
            body.date,
            body.submit_key,
        )
    return _inserted(inserted, response)


@router.post(
    "/meals/copy-yesterday",
    operation_id="nutrition_copy_yesterday",
    summary="Copy yesterday's meal slot into one meal now",
    status_code=201,
    responses={
        200: {
            "description": "Already copied today: the first copy",
            "model": MealWritten,
        },
        **problem_responses(*_ERRORS, Code.invalid_input, Code.not_found),
    },
)
async def copy_yesterday(
    body: MealCopyYesterday,
    response: Response,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> MealWritten:
    slot = body.slot.strip().lower()
    if slot not in service.MEAL_TYPES:
        raise ApiError(Code.invalid_input, "Choose a meal type.")
    with _within_columns():
        inserted = await service.copy_yesterday(
            found.actor, found.user_id, await _household_of(found)(), slot
        )
    if inserted is None:
        raise ApiError(Code.not_found, "Nothing was logged in that slot yesterday.")
    return _inserted(inserted, response)


@router.post(
    "/meals/{meal_id}/sheet-edit",
    operation_id="nutrition_edit_meal_from_sheet",
    summary="Save the Today edit sheet for one of the signed-in person's meals",
    responses=problem_responses(
        *_ERRORS, Code.invalid_input, Code.not_found, Code.conflict
    ),
)
async def edit_meal_from_sheet(
    meal_id: str,
    body: MealSheetEdit,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> MealWritten:
    meal = await _owned(found, meal_id)
    with _within_columns(), _one_of_a_kind():
        saved = await service.edit_from_sheet(
            found.actor,
            found.user_id,
            await _household_of(found)(),
            meal,
            service.SheetEdit(
                meal_type=body.meal_type,
                logged_time=body.logged_time,
                item_amounts=body.item_amounts,
                servings=body.servings,
            ),
        )
    return _written(service.Logged(saved, False, []))


@router.get(
    "/day-totals",
    operation_id="nutrition_list_day_totals",
    summary="Each logged day's totals over one local day or a range of days",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def list_day_totals(
    date: str | None = None,
    start: str | None = Query(default=None, alias="from"),
    end: str | None = Query(default=None, alias="to"),
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> NutritionSummary:
    first, last, tz = await _window(found, date, start, end)
    with placeable_days():
        meals = await service.meals_between(
            found.actor, found.user_id, first, last, tz, items=False
        )
    return NutritionSummary(
        start=first,
        end=last,
        days=[DayTotals.model_validate(d) for d in service.days_of(meals, tz)],
    )


# ---- Settings > Export (``POST /settings/export``, ``settings.ts``)


def _limiter(request: Request) -> RateLimiter:
    found = getattr(request.app.state, "rate_limiter", None)
    return found if isinstance(found, RateLimiter) else DEFAULT_LIMITER


@router.post(
    "/exports",
    operation_id="nutrition_create_export",
    summary="Export the signed-in person's data as a ZIP behind a 60-minute link",
    responses=problem_responses(Code.unauthenticated, Code.rate_limited),
)
async def create_export(
    request: Request,
    found: Viewer = Depends(viewer),  # noqa: B008
) -> ExportCreated:
    """Any signed-in person, in a household or not, exports their own data. It spends
    the person's ``user:<id>`` bucket, the one TS's ``checkRateLimit`` spends; over
    it is a 429 and nothing is built."""
    limit = await _limiter(request).check_user(found.user_id)
    if not limit.allowed:
        raise ApiError(
            Code.rate_limited,
            "Too many requests. Try again in a minute.",
            headers=(("Retry-After", str(limit.retry_after_seconds or 60)),),
        )
    settings = request.app.state.settings
    result = await service.export_all_data(
        found.actor, found.user_id, settings.session_secret
    )
    path = result.download_path
    c = result.counts
    return ExportCreated(
        counts=ExportCounts(
            meals=c.meals,
            water=c.water,
            weight=c.weight,
            meal_items=c.meal_items,
            goal_days=c.goal_days,
        ),
        goals=result.goals,
        profile=result.profile,
        download_path=path,
        url=None if path is None else base_url(request, settings) + path,
    )


# ---- ``GET /exports/{token}`` (``exports-route.ts``)

# The same body for every failure, so a caller cannot probe a token's validity.
EXPORT_DOWNLOAD_NOT_FOUND = "Not found"

exports_router = APIRouter(tags=["export"])


@exports_router.api_route(
    "/exports/{token}",
    # Hono answers HEAD from the GET handler, headers and status alike.
    methods=["GET", "HEAD"],
    # A link handed to a person, not an operation of the generated client: like the
    # OAuth routes, it sits at the root and stays out of the contract.
    include_in_schema=False,
    response_class=Response,
    responses={
        200: {"content": {"application/zip": {}}, "description": "The archive."},
        404: {"content": {"text/plain": {}}, "description": "No such live archive."},
        429: {"description": "Rate limited."},
    },
)
async def download_export(token: str, request: Request) -> Response:
    """The archive a signed export link names, while it is live. The link is the only
    credential: no session is read, and the archive is read as the system once the
    token has named its person."""
    settings = request.app.state.settings
    ip = client_ip(request, settings.client_ip_config())
    limit = await _limiter(request).check_auth(rate_limit_key_for_ip(ip))
    headers = {
        "X-RateLimit-Limit": str(limit.limit),
        "X-RateLimit-Remaining": str(limit.remaining),
    }
    if not limit.allowed:
        headers["Retry-After"] = str(limit.retry_after_seconds or 60)
        return JSONResponse(
            {
                "error": "rate_limited",
                "error_description": (
                    f"Rate limit exceeded ({limit.limit} requests per minute). "
                    f"Retry after {limit.retry_after_seconds}s."
                ),
            },
            status_code=429,
            headers=headers,
        )
    user_id = service.verify_export_token(
        token, clock.now_ms(), settings.session_secret
    )
    archive = await service.read_archive(user_id) if user_id else None
    if archive is None:
        return Response(
            EXPORT_DOWNLOAD_NOT_FOUND,
            status_code=404,
            media_type="text/plain; charset=utf-8",
            headers=headers,
        )
    return Response(
        archive,
        media_type="application/zip",
        headers={
            **headers,
            "Content-Disposition": 'attachment; filename="foodable-export.zip"',
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex",
        },
    )


# The domain's routes: ``/api/v1/nutrition`` and the export download at the root.
routes = APIRouter()
routes.include_router(router)
routes.include_router(exports_router)
