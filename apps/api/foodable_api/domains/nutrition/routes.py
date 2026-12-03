"""``/api/v1/nutrition``: the signed-in person's meals (the log sheet, a meal's
page) and their day totals. Writes take the one meal write path
(``service.log_meal``), so a meal logged here and one logged by an agent are
alike."""

from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from psycopg import errors as pg_errors

from foodable_api.core.auth.viewer import Viewer, member_viewer
from foodable_api.core.db import DatabaseError
from foodable_api.core.errors import ApiError, Code, problem_responses
from foodable_api.domains.foods import service as foods
from foodable_api.domains.nutrition import service
from foodable_api.domains.nutrition.schemas import (
    DayTotals,
    MealCreate,
    MealItemIn,
    MealList,
    MealOut,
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


_UNPLACEABLE = (
    pg_errors.DatetimeFieldOverflow,
    pg_errors.InvalidDatetimeFormat,
    pg_errors.InvalidTimeZoneDisplacementValue,
)


@contextmanager
def _placeable_days() -> Generator[None]:
    """A day Postgres cannot place on its timeline (past year 9999, or one
    ``Date.UTC`` rolls far out) is the caller's input, not a server fault."""
    try:
        yield
    except DatabaseError as error:
        if isinstance(error.__cause__, _UNPLACEABLE):
            raise ApiError(Code.invalid_input, str(error)) from error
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
    with _placeable_days():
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
        found.actor, found.user_id, body.logged_at
    )
    write = service.MealWrite(
        description=body.description,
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
        found.actor, found.user_id, body.logged_at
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
    summary="Delete one of the signed-in person's meals",
    status_code=204,
    responses=problem_responses(*_ERRORS, Code.invalid_input, Code.not_found),
)
async def delete_meal(
    meal_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Response:
    if not await service.delete_meal(found.actor, found.user_id, str(meal_id)):
        raise ApiError(Code.not_found, f"No meal found with id {meal_id}.")
    return Response(status_code=204)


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
    with _placeable_days():
        meals = await service.meals_between(
            found.actor, found.user_id, first, last, tz, items=False
        )
    return NutritionSummary(
        start=first,
        end=last,
        days=[DayTotals.model_validate(d) for d in service.days_of(meals, tz)],
    )
