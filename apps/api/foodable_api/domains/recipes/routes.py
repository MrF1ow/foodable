"""``/api/v1/recipes``: recipes and their ingredients, each person's version and
portions, cooking, the week plan and share links (what the web's recipe pages read
and write).

A person's own writes run outside the agent-action guard, as the TypeScript web
routes do. An id the viewer's household does not hold (unknown, gone, or another
household's, which row level security hides) is 404 ``not_found``. Share links are
404 while ``mcp-share-links`` is off for the household, as the web's are.
"""

import math
from collections.abc import Sequence
from typing import Any, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response

from foodable_api.core import flags as feature_flags
from foodable_api.core.auth.viewer import Viewer, member_viewer, require_action
from foodable_api.core.client_ip import client_ip, rate_limit_key_for_ip
from foodable_api.core.errors import ApiError, Code, problem_responses
from foodable_api.core.js_text import js_trim
from foodable_api.core.origin import base_url
from foodable_api.core.permissions import Target, can
from foodable_api.core.rate_limit import RateLimiter
from foodable_api.core.tool_context import CallerActor
from foodable_api.core.tz import validate_tz
from foodable_api.domains.foods import service as foods
from foodable_api.domains.household import service as household
from foodable_api.domains.kitchen import service as kitchen
from foodable_api.domains.profile import service as profile
from foodable_api.domains.recipes import service
from foodable_api.domains.recipes.schemas import (
    AlignCreate,
    AlignKeptOut,
    AlignOut,
    CookCreate,
    CookOut,
    CookPerson,
    CookShortfallOut,
    CookUnmeasuredOut,
    FavouriteSet,
    FetchRefusalList,
    FetchRefusalsCleared,
    GroceryLineAdded,
    GroceryLineOut,
    ImportFromText,
    ImportFromUrl,
    ImportOutcomeOut,
    ImportProblemOut,
    ImportProblemRow,
    ImportRow,
    ImportShared,
    ImportSourceOut,
    IngredientCreate,
    IngredientOut,
    IngredientRow,
    IngredientUpdate,
    LineChange,
    MemberOut,
    MemberVersionOut,
    MentionKey,
    MissingGroceryCreate,
    MissingLineOut,
    MissingNeededByOut,
    MissingOut,
    OverrideRow,
    PlanCreate,
    PlanCreated,
    PlanMissingAdded,
    PlanMissingCreate,
    PlanOut,
    PlanRow,
    PlanRows,
    PlanRuleRow,
    PlanUpdate,
    PlanUpdated,
    PortionOut,
    PortionRow,
    PortionSet,
    QuantityOut,
    RecipeCreate,
    RecipeDetail,
    RecipeEatenRow,
    RecipeEatenRows,
    RecipeGroceryAdded,
    RecipeGroceryCreate,
    RecipeLineOut,
    RecipeList,
    RecipeLogCreate,
    RecipeLoggedOut,
    RecipeOut,
    RecipeRow,
    RecipeRows,
    RecipeSaved,
    RecipeUpdate,
    RemainderLineOut,
    Repeat,
    ResetCreate,
    ResetDone,
    ResetPreviewOut,
    SharedImportOut,
    ShareDocumentOut,
    ShareKind,
    ShareLinkCreate,
    ShareLinkCreated,
    ShareLinkList,
    ShareLinkOut,
    ShareViewOut,
    Slot,
    UnresolvedLineDrop,
    UnresolvedLineResolve,
    VariantAction,
    VariantChangeOut,
    VariantChangeSet,
    VariantCleared,
    Verification,
    VersionDifferenceOut,
    VersionsCompareOut,
)

router = APIRouter(prefix="/api/v1/recipes", tags=["recipes"])

_ERRORS = (Code.unauthenticated, Code.no_household)
# The web's gates: reading needs a member; editing a recipe is ``recipe.edit``;
# a person's own version and portions are
# ``recipe.edit_person``, open to every member for themselves.
_EDITOR = require_action("recipe.edit")
_PERSON = require_action("recipe.edit_person")
_MANAGER = require_action("household.manage")


# Leaves a field as it is (the service's own marker).
_UNSET: Any = service._UNSET  # pyright: ignore[reportPrivateUsage]


def _household(found: Viewer) -> str:
    return str(found.household_id)


def _db(found: Viewer) -> service.Db:
    return service.Db(found.actor)


def _recipe(recipe: service.Recipe) -> RecipeOut:
    return RecipeOut(
        id=recipe.id,
        creator_id=recipe.creator_id,
        name=recipe.name,
        yield_portions=recipe.yield_portions,
        instructions=recipe.instructions,
        source_url=recipe.source_url,
        tags=list(recipe.tags),
        notes=recipe.notes,
        prep_minutes=recipe.prep_minutes,
        cook_minutes=recipe.cook_minutes,
        verification=recipe.verification,
        draft_expires_at=recipe.draft_expires_at,
    )


def _quantity(quantity: service.Quantity | None) -> QuantityOut | None:
    return (
        None
        if quantity is None
        else QuantityOut(amount=quantity.amount, unit=quantity.unit)
    )


def _ingredient(row: service.Ingredient) -> IngredientOut:
    return IngredientOut(
        id=row.id,
        recipe_id=row.recipe_id,
        display_name=row.display_name,
        quantity=_quantity(row.quantity),
        food_id=row.food_id,
        sort_order=row.sort_order,
        note=row.note,
    )


async def _require(found: Viewer, recipe_id: UUID) -> service.Recipe:
    recipe = await _db(found).get_recipe(_household(found), str(recipe_id))
    if recipe is None:
        raise ApiError(Code.not_found)
    return recipe


async def _require_ingredient(
    found: Viewer, recipe_id: UUID, ingredient_id: UUID
) -> None:
    rows = await _db(found).list_ingredients(_household(found), str(recipe_id))
    if not any(r.id == str(ingredient_id) for r in rows):
        # Named, so the web can tell a line already gone from a recipe gone.
        raise ApiError(Code.not_found, "Unknown ingredient.")


# ---- recipes


@router.get(
    "/recipes",
    operation_id="recipes_list_recipes",
    summary="The household's saved recipes (or its drafts), by name",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def list_recipes(
    q: str | None = None,
    verification: Verification = "verified",
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> RecipeList:
    recipes = await _db(found).list_recipes(_household(found), verification)
    return RecipeList(
        recipes=[
            _recipe(r) for r in recipes if service.matches_recipe_query(r, q or "")
        ]
    )


@router.post(
    "/recipes",
    operation_id="recipes_create_recipe",
    summary="Add a saved recipe with no ingredients yet",
    status_code=201,
    responses=problem_responses(*_ERRORS, Code.forbidden, Code.invalid_input),
)
async def create_recipe(body: RecipeCreate, found: Viewer = _EDITOR) -> RecipeOut:
    recipe = await service.create_recipe(
        _db(found),
        household_id=_household(found),
        creator_id=found.user_id,
        name=body.name,
        yield_portions=body.yield_portions,
        instructions=body.instructions,
        source_url=body.source_url,
        tags=body.tags,
        notes=body.notes,
        prep_minutes=body.prep_minutes,
        cook_minutes=body.cook_minutes,
    )
    return _recipe(recipe)


@router.get(
    "/recipes/{recipe_id}",
    operation_id="recipes_get_recipe",
    summary="A recipe as the viewer cooks it: their version and their portions",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def get_recipe(
    recipe_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> RecipeDetail:
    await _require(found, recipe_id)
    view = await service.get_recipe_view(
        _db(found), _household(found), str(recipe_id), found.user_id
    )
    return RecipeDetail(
        recipe=_recipe(view.recipe),
        portion_count=view.portion_count,
        has_version=view.variant is not None,
        lines=[
            RecipeLineOut(
                **_ingredient(v.line).model_dump(),
                change=cast("LineChange | None", v.change),
                per_portion_amount=v.per_portion_amount,
                person_amount=v.person_amount,
            )
            for v in view.lines
        ],
    )


@router.patch(
    "/recipes/{recipe_id}",
    operation_id="recipes_update_recipe",
    summary="Change a recipe's fields; a saved recipe may not fail its check",
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def update_recipe(
    recipe_id: UUID, body: RecipeUpdate, found: Viewer = _EDITOR
) -> RecipeOut:
    await _require(found, recipe_id)
    sent = body.model_dump(exclude_unset=True)
    if "name" in sent and sent["name"] is None:
        raise ApiError(Code.invalid_input, "Enter a recipe name.")
    if "yield_portions" in sent and sent["yield_portions"] is None:
        raise ApiError(Code.invalid_input, "Enter how many portions it makes.")
    recipe = await service.update_recipe(
        _db(found), _household(found), str(recipe_id), **sent
    )
    return _recipe(recipe)


@router.delete(
    "/recipes/{recipe_id}",
    operation_id="recipes_delete_recipe",
    summary="Delete a recipe (its creator, or the owner)",
    status_code=204,
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def delete_recipe(recipe_id: UUID, found: Viewer = _EDITOR) -> Response:
    household_id = _household(found)
    deleted = await service.delete_recipe(
        _db(found),
        household_id,
        str(recipe_id),
        found.user_id,
        can(found.user_id, found.role, "recipe.delete_any").ok,
        service.notifier_for(found.actor, household_id, found.user_id),
    )
    if not deleted:
        raise ApiError(Code.not_found)
    return Response(status_code=204)


@router.post(
    "/recipes/{recipe_id}/save",
    operation_id="recipes_save_recipe",
    summary="Save a draft once it passes its check",
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def save_recipe(recipe_id: UUID, found: Viewer = _EDITOR) -> RecipeSaved:
    await _require(found, recipe_id)
    try:
        saved, already, problems, recipe = await service.save_recipe_draft(
            _db(found), _household(found), str(recipe_id)
        )
    except service.RecipeInputError as err:
        # A draft discarded while this save waited for its lock is gone, as it
        # is to a save sent after the discard: 404, not a refusal to show.
        if err.detail == "Unknown recipe.":
            raise ApiError(Code.not_found) from err
        raise
    return RecipeSaved(
        saved=saved,
        already_saved=already,
        problems=[p.message for p in problems],
        recipe=_recipe(recipe),
    )


# ---- ingredients


@router.post(
    "/recipes/{recipe_id}/ingredients",
    operation_id="recipes_create_ingredient",
    summary="Add an ingredient by catalog food or by name",
    status_code=201,
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def create_ingredient(
    recipe_id: UUID, body: IngredientCreate, found: Viewer = _EDITOR
) -> IngredientOut:
    await _require(found, recipe_id)
    household_id = _household(found)
    if body.food_id is not None:
        row = await service.add_ingredient_by_id(
            _db(found),
            household_id,
            str(recipe_id),
            str(body.food_id),
            amount=body.amount,
            unit=body.unit,
            note=body.note,
        )
    elif body.name is not None:
        try:
            row = await service.add_manual_ingredient(
                _db(found),
                household_id,
                str(recipe_id),
                body.name,
                amount=body.amount,
                unit=body.unit,
                on_similar="create" if body.new_food else "ask",
            )
        except foods.SimilarFoodsError as err:
            raise _similar(err) from err
    else:
        raise ApiError(Code.invalid_input, "Pass food_id or name.")
    await _remember_alias(found, row.food_id, body.remember_alias)
    return _ingredient(row)


def _similar(err: foods.SimilarFoodsError) -> ApiError:
    """ "Did you mean": a 409 with the foods it may be, as the Kitchen's adds."""
    return ApiError(
        Code.conflict, str(err), similar=foods.similar_foods_wire(err.entries)
    )


async def _remember_alias(
    found: Viewer, food_id: str | None, alias: str | None
) -> None:
    """The name typed, kept as an alias of the food picked (the similar-foods
    question's "remember"), after the write it named the food for."""
    if alias and food_id:
        await kitchen.remember_alias(found.actor, _household(found), food_id, alias)


@router.patch(
    "/recipes/{recipe_id}/ingredients/{ingredient_id}",
    operation_id="recipes_update_ingredient",
    summary="Change an ingredient's amount, unit, note or food",
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def update_ingredient(
    recipe_id: UUID,
    ingredient_id: UUID,
    body: IngredientUpdate,
    found: Viewer = _EDITOR,
) -> IngredientOut:
    await _require(found, recipe_id)
    await _require_ingredient(found, recipe_id, ingredient_id)
    sent = body.model_dump(exclude_unset=True)
    try:
        row = await service.edit_recipe_ingredient(
            _db(found),
            _household(found),
            str(recipe_id),
            str(ingredient_id),
            amount=sent.get("amount", _UNSET),
            unit=body.unit,
            note=sent.get("note", _UNSET),
            food_id=None if body.food_id is None else str(body.food_id),
            food_name=body.food_name,
            on_similar="create" if body.new_food else "ask",
        )
    except foods.SimilarFoodsError as err:
        raise _similar(err) from err
    await _remember_alias(found, row.food_id, body.remember_alias)
    return _ingredient(row)


@router.delete(
    "/recipes/{recipe_id}/ingredients/{ingredient_id}",
    operation_id="recipes_delete_ingredient",
    summary="Take an ingredient out; a saved recipe may not fail its check",
    status_code=204,
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def delete_ingredient(
    recipe_id: UUID, ingredient_id: UUID, found: Viewer = _EDITOR
) -> Response:
    await _require(found, recipe_id)
    await _require_ingredient(found, recipe_id, ingredient_id)
    await service.remove_recipe_ingredient(
        _db(found), _household(found), str(recipe_id), str(ingredient_id)
    )
    return Response(status_code=204)


# ---- the viewer's portions and version


@router.put(
    "/recipes/{recipe_id}/portions/me",
    operation_id="recipes_set_portion",
    summary="How many portions the viewer eats of this recipe",
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def set_portion(
    recipe_id: UUID, body: PortionSet, found: Viewer = _PERSON
) -> PortionOut:
    await _require(found, recipe_id)
    portion = await service.set_person_portion(
        _db(found), _household(found), str(recipe_id), found.user_id, body.portion_count
    )
    return PortionOut(
        recipe_id=portion.recipe_id,
        user_id=portion.user_id,
        portion_count=portion.portion_count,
    )


@router.post(
    "/recipes/{recipe_id}/variants/me/changes",
    operation_id="recipes_create_variant_change",
    summary="One change to the viewer's version: remove, amount, swap or add",
    status_code=201,
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def create_variant_change(
    recipe_id: UUID, body: VariantChangeSet, found: Viewer = _PERSON
) -> VariantChangeOut:
    await _require(found, recipe_id)
    row = await service.set_recipe_variant(
        _db(found),
        household_id=_household(found),
        recipe_id=str(recipe_id),
        user_id=found.user_id,
        action=body.action,
        ingredient_id=None if body.ingredient_id is None else str(body.ingredient_id),
        amount=body.amount,
        unit=body.unit,
        food_id=None if body.food_id is None else str(body.food_id),
    )
    # The person's future meals of this recipe follow their changed version.
    await service.resnapshot_after_write(
        found.actor, _household(found), [str(recipe_id)]
    )
    return VariantChangeOut(
        id=row.id,
        recipe_id=row.recipe_id,
        user_id=row.user_id,
        ingredient_id=row.ingredient_id,
        action=cast("VariantAction", row.action),
        amount=row.amount,
        unit=row.unit,
        food_id=row.food_id,
        display_name=row.display_name,
    )


@router.delete(
    "/recipes/{recipe_id}/variants/me",
    operation_id="recipes_clear_variant",
    summary="Go back to the base recipe: the viewer's whole version goes",
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def clear_variant(
    recipe_id: UUID, ingredient_id: str | None = None, found: Viewer = _PERSON
) -> VariantCleared:
    """``ingredient_id`` takes back that one change (the web's per-line Use the
    base); left out, the whole version goes. Sent blank, it is refused."""
    await _require(found, recipe_id)
    cleared = await service.clear_recipe_variant(
        _db(found),
        household_id=_household(found),
        recipe_id=str(recipe_id),
        user_id=found.user_id,
        ingredient_id=ingredient_id,
    )
    await service.resnapshot_after_write(
        found.actor, _household(found), [str(recipe_id)]
    )
    return VariantCleared(cleared=cleared)


# ---- cooking

# The cook sheet's cap (``COOK_SERVINGS_MAX``).
COOK_SERVINGS_MAX = 999
_COOK_SLOTS = ("breakfast", "lunch", "dinner", "snack")


async def _meal_slot(found: Viewer, sent: str | None) -> str:
    """The sheet's slot, else the meal of the viewer's clock (``guessMealType``)."""
    slot = js_trim(sent or "").lower()
    if slot in _COOK_SLOTS:
        return slot
    zone = await profile.user_timezone(found.actor, found.user_id)
    return service.guess_meal_type(zone if validate_tz(zone) else "UTC")


def _people_of(people: list[CookPerson]) -> list[service.MemberPortion]:
    return [service.MemberPortion(str(p.member_id).lower(), p.portions) for p in people]


@router.post(
    "/recipes/{recipe_id}/log",
    operation_id="recipes_log_recipe_for_people",
    summary="Log a saved recipe as meals for people, on a day or through a range",
    status_code=201,
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def log_recipe(
    recipe_id: UUID,
    body: RecipeLogCreate,
    found: Viewer = _EDITOR,
) -> RecipeLoggedOut:
    logged = await service.log_recipe_for_people(
        found.actor,
        _household(found),
        str(recipe_id),
        _people_of(body.people),
        day=body.date,
        through=body.through,
        meal_type=body.meal_type,
        submit_key=body.submit_key,
    )
    return RecipeLoggedOut(
        meal_ids=[UUID(m) for m in logged.meal_ids],
        log_batch_id=None if logged.log_batch_id is None else UUID(logged.log_batch_id),
    )


@router.post(
    "/recipes/{recipe_id}/cook",
    operation_id="recipes_cook_recipe",
    summary="Cook a saved recipe: its ingredients come out of the fridge",
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def cook_recipe(
    recipe_id: UUID, body: CookCreate, found: Viewer = _EDITOR
) -> CookOut:
    await _require(found, recipe_id)
    # The web's cook sheet (``/recipes/:id/cook/confirm``): Ate it (``log_meals``)
    # logs the people, Cooked it only moves the stock.
    if not math.isfinite(body.total_portions) or body.total_portions <= 0:
        raise ApiError(Code.invalid_input, "Enter servings greater than zero.")
    if body.total_portions > COOK_SERVINGS_MAX:
        raise ApiError(
            Code.invalid_input,
            f"Keep it to {COOK_SERVINGS_MAX} servings or fewer.",
        )
    household_id = _household(found)
    people = _people_of(body.people)
    log_meals = body.log_meals
    if body.log_serving and not people and "log_meals" not in body.model_fields_set:
        # Legacy, remove after the next release: the old sheet's one serving for the person
        # cooking is Ate it for them alone at one portion.
        people = [service.MemberPortion(found.user_id.lower(), 1)]
        log_meals = True
    if log_meals:
        # Before any stock moves: who it is for must be members, each once, at
        # portions above 0 and at most 999. Cooked it logs nobody, so the people
        # it posts are not checked.
        checked = service.check_log_people(people)
        await service.require_household_people(found.actor, household_id, checked)
        people = checked
    # Whose version comes off the kitchen: the one the sheet shows, a member's, or
    # the base when it named nobody or someone outside the household
    # (``cookVersionOf``); the people are who the meals are logged for, each from
    # their own version, and do not change what the sheet previewed.
    members = {
        str(m["user_id"]).lower()
        for m in await household.list_members(found.actor, household_id)
    }
    version = "" if body.version is None else str(body.version).lower()
    submit_key = service.clean_submit_key(body.submit_key)
    versions = (
        [service.MemberPortion(version, body.total_portions)]
        if version in members
        else []
    )
    done = await service.cook_recipe(
        found.actor,
        household_id,
        str(recipe_id),
        body.total_portions,
        members=versions,
        deduct_stock=body.deduct_stock,
        actor_user_id=found.user_id,
        submit_key=submit_key,
        log=(
            service.CookLog(people, await _meal_slot(found, body.meal_type))
            if log_meals
            else None
        ),
    )
    return CookOut(
        already_cooked=done.already_cooked,
        meal_ids=[UUID(m) for m in done.meal_ids],
        total_portions=done.total_portions,
        shortfalls=[
            CookShortfallOut(
                food_id=s.food_id,
                display_name=s.display_name,
                amount=s.amount,
                unit=s.unit,
                unknown_factor=s.unknown_factor,
            )
            for s in done.shortfalls
        ],
        unmeasured=[
            CookUnmeasuredOut(food_id=u.food_id, display_name=u.display_name)
            for u in done.unmeasured
        ],
    )


async def _household_members(
    found: Viewer, ids: Sequence[UUID], refusal: str
) -> list[str]:
    """``ids``, each a member of the caller's household, else 422 ``refusal``."""
    members = {
        str(m["user_id"]).lower()
        for m in await household.list_members(found.actor, _household(found))
    }
    named = [str(m).lower() for m in ids]
    if any(m not in members for m in named):
        raise ApiError(Code.invalid_input, refusal)
    return named


# ---- the week plan


def _plan(wire: dict[str, Any]) -> PlanOut:
    return PlanOut(
        plan_id=wire["plan_id"],
        recipe_id=wire["recipe_id"],
        recipe_name=wire["recipe_name"],
        date=wire["date"],
        slot=wire["slot"],
        servings=wire["servings"],
        repeats=bool(wire.get("repeats")),
        member_ids=list(wire.get("member_ids") or []),
    )


@router.post(
    "/plans",
    operation_id="recipes_create_plan",
    summary="Put a saved recipe on a day and meal, once or on a repeat",
    status_code=201,
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def create_plan(body: PlanCreate, found: Viewer = _EDITOR) -> PlanCreated:
    await _require(found, body.recipe_id)
    # Naming people is a read of their versions: any member may be named, and
    # only a member (TS's web Add to plan).
    member_ids = await _household_members(
        found, body.member_ids, "Pick people who are in the household."
    )
    stored: list[float] = []
    try:
        _text, out = await service.plan_recipe_as_tool(
            found.actor,
            CallerActor(
                user_id=found.user_id,
                role=found.role or "member",
                is_owner=found.role == "owner",
                household_id=_household(found),
            ),
            recipe_id=str(body.recipe_id),
            day=body.date,
            slot=body.slot,
            servings=body.servings,
            repeat=body.repeat,
            days=body.days,
            member_ids=member_ids,
            stored=stored,
        )
    except ValueError as err:
        raise ApiError(Code.not_found) from err
    asked = await service.asked_plan_servings(
        _db(found), _household(found), str(body.recipe_id), member_ids, body.servings
    )
    return PlanCreated(
        plan=_plan(out["plan"]),
        already_planned=out["already_planned"],
        planned_servings=stored[0],
        asked_servings=asked,
    )


@router.delete(
    "/plans/{plan_id}",
    operation_id="recipes_delete_plan",
    summary="Take one day off the plan, or end a repeat from that day",
    status_code=204,
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def delete_plan(
    plan_id: str,
    scope: Literal["day", "series"] = "day",
    found: Viewer = _EDITOR,
) -> Response:
    if service.parse_rule_entry_id(plan_id) is None and not service.repo.is_uuid(
        plan_id
    ):
        raise ApiError(Code.not_found)
    removed = await service.unplan_as_person(
        found.actor, _household(found), plan_id, found.user_id, scope
    )
    if not removed:
        raise ApiError(Code.not_found)
    return Response(status_code=204)


# ---- share links (``mcp-share-links``)


async def _share_links_on(found: Viewer) -> None:
    if not await feature_flags.is_enabled(
        "mcp-share-links", _household(found), found.role
    ):
        raise ApiError(Code.not_found)


def _link(link: service.ShareLink) -> ShareLinkOut:
    return ShareLinkOut(
        id=link.id,
        kind=cast("ShareKind", link.kind),
        target_id=link.target_id,
        created_by=link.created_by,
        created_at=link.created_at,
        expires_at=link.expires_at,
        revoked_at=link.revoked_at,
    )


@router.post(
    "/share-links",
    operation_id="recipes_create_share_link",
    summary="A read-only link to a saved recipe or to the grocery list",
    status_code=201,
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def create_share_link(
    body: ShareLinkCreate,
    request: Request,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> ShareLinkCreated:
    await _share_links_on(found)
    link, token = await service.create_share_link(
        _db(found),
        household_id=_household(found),
        kind=body.kind,
        target_id=None if body.recipe_id is None else str(body.recipe_id),
        created_by=found.user_id,
        expires_in_days=body.expires_in_days,
    )
    origin = base_url(request, request.app.state.settings)
    return ShareLinkCreated(link=_link(link), url=service.share_link_url(origin, token))


@router.get(
    "/share-links",
    operation_id="recipes_list_share_links",
    summary="The household's live share links",
    responses=problem_responses(*_ERRORS, Code.not_found),
)
async def list_share_links(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> ShareLinkList:
    await _share_links_on(found)
    links = await service.list_share_links(_db(found), _household(found))
    return ShareLinkList(links=[_link(x) for x in links])


@router.delete(
    "/share-links/{link_id}",
    operation_id="recipes_delete_share_link",
    summary="Revoke a share link: it stops working at once",
    status_code=204,
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def delete_share_link(
    link_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Response:
    await _share_links_on(found)
    revoked = await service.revoke_share_link(
        _db(found), _household(found), str(link_id)
    )
    if revoked is None:
        raise ApiError(Code.not_found)
    return Response(status_code=204)


# ---- drafts and the grocery list


@router.delete(
    "/recipes/{recipe_id}/draft",
    operation_id="recipes_discard_draft",
    summary="Throw an imported draft away; a saved recipe is a 409",
    status_code=204,
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.conflict, Code.invalid_input
    ),
)
async def discard_draft(recipe_id: UUID, found: Viewer = _EDITOR) -> Response:
    recipe = await _require(found, recipe_id)

    def saved(name: str) -> ApiError:
        return ApiError(
            Code.conflict, f"{name} was already saved, so it was not discarded."
        )

    if not service.is_draft(recipe):
        raise saved(recipe.name)
    owner = can(found.user_id, found.role, "recipe.delete_any", Target())
    service.assert_can_delete(recipe, found.user_id, owner.ok)
    db = _db(found)
    if not await db.delete_draft(_household(found), recipe.id):
        now = await db.get_recipe(_household(found), recipe.id)
        if now is None:
            raise ApiError(Code.not_found)
        raise saved(now.name)
    return Response(status_code=204)


@router.post(
    "/recipes/{recipe_id}/foods/{food_id}/grocery",
    operation_id="recipes_add_ingredient_to_grocery",
    summary="Put one of the recipe's foods on the grocery list, its usual way",
    responses=problem_responses(
        *_ERRORS, Code.not_found, Code.conflict, Code.invalid_input
    ),
)
async def add_ingredient_to_grocery(
    recipe_id: UUID,
    food_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> GroceryLineAdded:
    recipe = await _require(found, recipe_id)
    if service.is_draft(recipe):
        raise ApiError(Code.conflict, service.RECIPE_DRAFT_REFUSAL)
    rows = await _db(found).list_ingredients(_household(found), recipe.id)
    if not any(r.food_id == str(food_id) for r in rows):
        raise ApiError(Code.not_found)
    added = await kitchen.add_line(
        found.actor,
        _household(found),
        kind="food",
        food_id=str(food_id),
        reuse_listed=True,
    )
    return GroceryLineAdded(
        line_id=added.line.id,
        store_id=added.line.store_id,
        already_on_list=added.already_on_list,
    )


@router.post(
    "/recipes/{recipe_id}/grocery",
    operation_id="recipes_add_recipe_to_grocery",
    summary="What a saved recipe still needs after the fridge, on the grocery list",
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def add_recipe_to_grocery(
    recipe_id: UUID, body: RecipeGroceryCreate, found: Viewer = _EDITOR
) -> RecipeGroceryAdded:
    await _require(found, recipe_id)
    member_ids = await _household_members(
        found, body.member_ids, "That person is not in this household."
    )
    done = await service.add_recipe_to_grocery_for_members(
        found.actor,
        household_id=_household(found),
        recipe_id=str(recipe_id),
        store_id=str(body.store_id),
        member_ids=member_ids,
        total_portions=body.total_portions,
    )
    return RecipeGroceryAdded(
        total_portions=done.total_portions,
        added=[
            GroceryLineOut(
                id=line.id,
                store_id=line.store_id,
                food_id=line.food_id,
                display_name=line.display_name,
                amount=line.amount,
                unit=line.unit,
                note=line.note,
            )
            for line in done.added
        ],
        lines=[
            RemainderLineOut(
                display_name=line.display_name,
                need=_quantity(line.need),
                remainder=_quantity(line.remainder),
                skipped=line.skipped,
                unmeasured=line.unmeasured,
            )
            for line in done.plan
        ],
    )


# ---- the week plan: changing an entry and what it is missing


@router.patch(
    "/plans/{plan_id}",
    operation_id="recipes_update_plan",
    summary="Move a planned recipe, or change its recipe, servings or repeat",
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def update_plan(
    plan_id: str, body: PlanUpdate, found: Viewer = _EDITOR
) -> PlanUpdated:
    if service.parse_rule_entry_id(plan_id) is None and not service.repo.is_uuid(
        plan_id
    ):
        raise ApiError(Code.not_found)
    done = await service.update_plan_as_person(
        found.actor,
        _household(found),
        plan_id,
        service.PlanPatch(
            recipe_id=None if body.recipe_id is None else str(body.recipe_id),
            day=body.date,
            slot=body.slot,
            servings=body.servings,
            repeat=body.repeat,
            days=body.days if body.repeat == "days" else None,
        ),
        found.user_id,
    )
    if done is None:
        raise ApiError(Code.not_found)
    out, wire = done
    return PlanUpdated(
        plan=_plan(wire),
        repeat=cast("Repeat", out.repeat),
        changed=not out.unchanged,
        already_planned=out.already_planned,
    )


@router.post(
    "/plans/missing/grocery",
    operation_id="recipes_add_plan_missing_to_grocery",
    summary="What the week's planned recipes are missing, on the grocery list",
    responses=problem_responses(*_ERRORS, Code.forbidden, Code.invalid_input),
)
async def add_plan_missing(
    body: PlanMissingCreate, found: Viewer = _EDITOR
) -> PlanMissingAdded:
    try:
        _text, out, missing = await service.add_plan_missing_counted(
            found.actor,
            _household(found),
            body.date_from,
            None if body.food_ids is None else [str(f) for f in body.food_ids],
        )
    except ValueError as err:
        # A grocery rule refused a line (the web's ``GroceryInputError``).
        raise ApiError(Code.invalid_input, str(err)) from err
    return PlanMissingAdded.model_validate({**out, "missing": missing})


@router.get(
    "/recipes/{recipe_id}/eaten",
    operation_id="recipes_list_recipe_eaten",
    summary="Who has this recipe in a meal today, and on one other day",
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def list_recipe_eaten(
    recipe_id: UUID,
    date: str | None = None,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> RecipeEatenRows:
    await _require(found, recipe_id)
    today_, rows = await service.recipe_eaten(
        found.actor, _household(found), str(recipe_id), date
    )
    return RecipeEatenRows(
        today=today_,
        meals=[
            RecipeEatenRow(
                meal_id=r.meal_id,
                user_id=r.owner_id,
                day=r.day,
                meal_type=r.meal_type,
                portions=r.portions,
            )
            for r in rows
        ],
    )


def _missing_out(lines: list[service.PlanMissingLine]) -> MissingOut:
    wires = [service.missing_wire(line) for line in lines]
    return MissingOut(
        missing=[
            MissingLineOut(
                food_id=w["food_id"],
                display_name=w["display_name"],
                amount=w["amount"],
                unit=w["unit"],
                unknown=w["unknown"],
                unmeasured=w["unmeasured"],
                needed_by=[
                    MissingNeededByOut(
                        meal_id=n["plan_id"],
                        recipe_id=n["recipe_id"],
                        recipe_name=n["recipe_name"],
                        date=n["date"],
                        slot=n["slot"],
                    )
                    for n in w["needed_by"]
                ],
            )
            for w in wires
        ]
    )


@router.get(
    "/missing-foods",
    operation_id="recipes_missing_for_meals",
    summary="What the recipe meals from one day to another still need beyond the fridge",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def missing_for_meals(
    from_: str = Query(alias="from"),
    to: str = Query(),
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> MissingOut:
    return _missing_out(
        await service.missing_for_meals(found.actor, _household(found), from_, to)
    )


@router.post(
    "/missing-foods/grocery",
    operation_id="recipes_add_meal_missing_to_grocery",
    summary="What the recipe meals from one day to another are missing, on the grocery list",
    responses=problem_responses(*_ERRORS, Code.forbidden, Code.invalid_input),
)
async def add_meal_missing(
    body: MissingGroceryCreate, found: Viewer = _EDITOR
) -> PlanMissingAdded:
    out, missing = await service.add_meal_missing_counted(
        found.actor,
        _household(found),
        body.from_,
        body.to,
        None if body.food_ids is None else [str(f) for f in body.food_ids],
    )
    return PlanMissingAdded.model_validate({**out, "missing": missing})


# ---- imports


def _outcome(
    outcome: service.ImportOutcome, message: str | None = None
) -> ImportOutcomeOut:
    wire = service.import_outcome_wire(outcome)
    return ImportOutcomeOut(
        status=wire["status"],
        recipe_id=wire["recipe_id"],
        recipe_name=wire["recipe_name"],
        verification=wire["verification"],
        problems=[ImportProblemOut(**p) for p in wire["problems"]],
        source=None if wire["source"] is None else ImportSourceOut(**wire["source"]),
        unresolved_lines=wire["unresolved_lines"],
        reader_failure=wire["reader_failure"],
        message=message or wire["message"],
        from_memory=wire["from_memory"],
        remembered_until=wire["remembered_until"],
    )


def _credit(credit: str | None) -> str | None:
    return None if credit is None else (service.js_trim(credit) or None)


@router.post(
    "/imports/url",
    operation_id="recipes_import_from_url",
    summary="Import a recipe from a link (or its pasted caption) as a draft",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def import_from_url(
    body: ImportFromUrl,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> ImportOutcomeOut:
    household_id = _household(found)
    reader_enabled = await service.recipe_link_reader_enabled(household_id)
    # As the web did: a blank link is not held by the pause (it is invalid).
    paused_text = body.paused_text if body.paused_text is not None else body.text
    if service.js_trim(body.url) != "" and service.link_import_paused(
        paused_text, reader_enabled
    ):
        return _outcome(
            service.paused_import_outcome(body.url),
            service.RECIPE_LINK_READER_PAUSED_WEB_MESSAGE,
        )
    config = await household.config_wire(found.actor, household_id)
    outcome = await service.import_recipe_from_url(
        found.actor,
        household_id=household_id,
        creator_id=found.user_id,
        url=body.url,
        fetcher=await service.recipe_import_fetcher(household_id),
        readers=config["preferences"]["social_readers"],
        text=body.text,
        credit=_credit(body.credit),
        text_origin=body.text_origin,
        retry=body.retry,
    )
    return _outcome(outcome)


@router.post(
    "/imports/text",
    operation_id="recipes_import_from_text",
    summary="Import a recipe from text someone pasted or shared, as a draft",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def import_from_text(
    body: ImportFromText,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> ImportOutcomeOut:
    outcome = await service.import_recipe_from_shared_text(
        found.actor,
        household_id=_household(found),
        creator_id=found.user_id,
        text=body.text,
        credit=_credit(body.credit),
        text_origin=body.text_origin,
    )
    return _outcome(outcome)


@router.post(
    "/imports/shared",
    operation_id="recipes_import_shared",
    summary="Import a recipe another Foodable shared (its link or its document)",
    status_code=201,
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def import_shared(
    body: ImportShared,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> SharedImportOut:
    await _share_links_on(found)
    url = service.js_trim(body.url) if body.url is not None else ""
    document = body.document or ""
    if url != "" and service.js_trim(document) != "":
        raise ApiError(Code.invalid_input, "Give either a url or a document, not both.")
    try:
        # Neither given is an empty paste, which the importer refuses in the
        # web's words ("Paste a share link or the recipe's JSON.").
        result = await service.import_shared_recipe_for_household(
            found.actor, _household(found), found.user_id, url or document
        )
    except Exception as err:
        failure = service.shared_import_failure(err)
        if failure is None:
            raise
        # ``reason`` is the failure's kind (``not_found``: a link that no longer
        # opens), which the web's error card words on its own.
        raise ApiError(Code.invalid_input, failure[1], reason=failure[0]) from err
    return SharedImportOut(
        recipe=_recipe(result.recipe),
        matched=result.matched,
        created=result.created,
        renamed_from=result.renamed_from,
    )


# ---- each member's version against the base (``household.align_recipe_versions``)

_ALIGNER = require_action("household.align_recipe_versions")


def _difference(d: service.VersionDifference) -> VersionDifferenceOut:
    return VersionDifferenceOut(
        kind=d.kind,
        ref=d.ref,
        row_key=d.row_key,
        ingredient_id=d.ingredient_id,
        display_name=d.display_name,
        base=_quantity(d.base),
        version=_quantity(d.version),
        food_id=d.food_id,
        food_name=d.food_name,
    )


@router.get(
    "/recipes/{recipe_id}/versions",
    operation_id="recipes_compare_versions",
    summary="The base lines, each member's differences from them, who uses the base",
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def compare_versions(
    recipe_id: UUID, found: Viewer = _ALIGNER
) -> VersionsCompareOut:
    recipe = await _require(found, recipe_id)
    db = _db(found)
    base = await db.list_ingredients(_household(found), recipe.id)
    overrides = await db.list_overrides(_household(found), recipe.id)
    members = await household.list_members(found.actor, _household(found))
    names = {str(m["user_id"]): str(m["display_name"] or "") for m in members}
    compare = service.compare_versions(
        recipe.id, base, overrides, [str(m["user_id"]) for m in members]
    )
    return VersionsCompareOut(
        recipe_id=compare.recipe_id,
        base=[_ingredient(r) for r in compare.base],
        versions=[
            MemberVersionOut(
                user_id=v.user_id,
                display_name=names.get(v.user_id, ""),
                override_count=v.override_count,
                differences=[_difference(d) for d in v.differences],
            )
            for v in compare.versions
        ],
        using_base=[
            MemberOut(user_id=u, display_name=names.get(u, ""))
            for u in compare.using_base
        ],
    )


@router.post(
    "/recipes/{recipe_id}/versions/align",
    operation_id="recipes_align_version_change",
    summary="Push one member's change into the base recipe, for everyone",
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def align_version_change(
    recipe_id: UUID, body: AlignCreate, found: Viewer = _ALIGNER
) -> AlignOut:
    await _require(found, recipe_id)
    done = await service.align_change(
        found.actor,
        household_id=_household(found),
        recipe_id=str(recipe_id),
        user_id=str(body.user_id),
        ref=body.ref,
        row_key=body.row_key,
    )
    await service.resnapshot_after_write(
        found.actor, _household(found), [str(recipe_id)]
    )
    return AlignOut(
        kind=done.kind,
        ingredient_id=done.ingredient_id,
        removed=done.removed,
        converted=done.converted,
        kept=[
            AlignKeptOut(user_id=u, action=cast("VariantAction", a))
            for u, a in done.kept
        ],
    )


@router.get(
    "/recipes/{recipe_id}/versions/{user_id}/reset",
    operation_id="recipes_preview_version_reset",
    summary="What resetting a member's version would take back, changing nothing",
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def preview_version_reset(
    recipe_id: UUID, user_id: UUID, found: Viewer = _ALIGNER
) -> ResetPreviewOut:
    await _require(found, recipe_id)
    preview = await service.preview_reset(
        _db(found),
        household_id=_household(found),
        recipe_id=str(recipe_id),
        user_id=str(user_id),
    )
    return ResetPreviewOut(
        user_id=preview.user_id,
        override_count=preview.override_count,
        row_keys=preview.row_keys,
        differences=[_difference(d) for d in preview.differences],
    )


@router.post(
    "/recipes/{recipe_id}/versions/{user_id}/reset",
    operation_id="recipes_reset_version",
    summary="Take back exactly the rows the preview showed; the member reads the base",
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def reset_version(
    recipe_id: UUID, user_id: UUID, body: ResetCreate, found: Viewer = _ALIGNER
) -> ResetDone:
    await _require(found, recipe_id)
    reset = await service.reset_variant(
        found.actor,
        household_id=_household(found),
        recipe_id=str(recipe_id),
        user_id=str(user_id),
        row_keys=body.row_keys,
    )
    await service.resnapshot_after_write(
        found.actor, _household(found), [str(recipe_id)]
    )
    return ResetDone(reset=reset)


# ---- the rows the web's recipe pages lay out, and the writes only the web makes


def _row(recipe: service.Recipe) -> RecipeRow:
    return RecipeRow(
        id=recipe.id,
        household_id=recipe.household_id,
        creator_id=recipe.creator_id,
        name=recipe.name,
        yield_portions=recipe.yield_portions,
        instructions=recipe.instructions,
        source_url=recipe.source_url,
        tags=list(recipe.tags),
        notes=recipe.notes,
        prep_minutes=recipe.prep_minutes,
        cook_minutes=recipe.cook_minutes,
        verification=recipe.verification,
        draft_expires_at=recipe.draft_expires_at,
        updated_at=recipe.updated_at,
    )


def _ingredient_row(row: service.Ingredient) -> IngredientRow:
    return IngredientRow(
        id=row.id,
        household_id=row.household_id,
        recipe_id=row.recipe_id,
        display_name=row.display_name,
        quantity=_quantity(row.quantity),
        food_id=row.food_id,
        sort_order=row.sort_order,
        note=row.note,
    )


def _override_row(row: service.Override) -> OverrideRow:
    return OverrideRow(
        id=row.id,
        household_id=row.household_id,
        recipe_id=row.recipe_id,
        user_id=row.user_id,
        ingredient_id=row.ingredient_id,
        action=cast("VariantAction", row.action),
        amount=row.amount,
        unit=row.unit,
        food_id=row.food_id,
        display_name=row.display_name,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _portion_row(row: service.Portion) -> PortionRow:
    return PortionRow(
        recipe_id=row.recipe_id,
        household_id=row.household_id,
        user_id=row.user_id,
        portion_count=row.portion_count,
    )


def _import_row(row: service.RecipeImport) -> ImportRow:
    return ImportRow(
        recipe_id=row.recipe_id,
        household_id=row.household_id,
        source_kind=row.source_kind,
        source_url=row.source_url,
        source_text=row.source_text,
        source_text_origin=row.source_text_origin,
        transcript=row.transcript,
        credit=row.credit,
        unresolved_lines=list(row.unresolved_lines),
        problems=[
            ImportProblemRow(
                code=p.code,
                message=p.message,
                ingredient_id=p.ingredient_id,
                line=p.line,
            )
            for p in row.problems
        ],
        dismissed_mentions=list(row.dismissed_mentions),
        imported_at=row.imported_at,
    )


@router.get(
    "/recipe-rows",
    operation_id="recipes_list_recipe_rows",
    summary="Every recipe and ingredient, or one recipe's rows with its versions",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def list_recipe_rows(
    recipe_id: UUID | None = None,
    ingredients: bool = True,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> RecipeRows:
    """The household's recipes, saved then drafts, each by name, with every
    ingredient; with ``recipe_id``, that recipe (none when it is not the
    household's), its ingredients, every member's version and portions, and its
    import. The viewer's favourites either way. ``ingredients`` false leaves the
    ingredients out (a page that lists the recipes alone)."""
    rows = await service.recipe_rows(
        _db(found),
        _household(found),
        found.user_id,
        None if recipe_id is None else str(recipe_id),
        ingredients=ingredients,
    )
    return RecipeRows(
        recipes=[_row(r) for r in rows.recipes],
        ingredients=[_ingredient_row(r) for r in rows.ingredients],
        overrides=[_override_row(r) for r in rows.overrides],
        portions=[_portion_row(r) for r in rows.portions],
        imports=[_import_row(r) for r in rows.imports],
        favourite_ids=rows.favourite_ids,
    )


def _plan_row(plan: service.RecipePlan) -> PlanRow:
    return PlanRow(
        id=plan.id,
        household_id=plan.household_id,
        recipe_id=plan.recipe_id,
        date=plan.date,
        slot=cast("Slot", plan.slot),
        servings=plan.servings,
        member_ids=list(plan.member_ids),
        created_by=plan.created_by,
        created_at=plan.created_at,
        rule_id=plan.rule_id,
    )


def _rule_row(rule: service.PlanRule) -> PlanRuleRow:
    return PlanRuleRow(
        id=rule.id,
        household_id=rule.household_id,
        recipe_id=rule.recipe_id,
        slot=cast("Slot", rule.slot),
        servings=rule.servings,
        starts_on=rule.starts_on,
        repeat=cast("Repeat", rule.repeat),
        days=list(rule.days),
        ends_on=rule.ends_on,
        skipped_on=list(rule.skipped_on),
        member_ids=list(rule.member_ids),
        created_by=rule.created_by,
        created_at=rule.created_at,
    )


# The Recipes page's week, and how far ahead a recipe's page lists its plans.
_PLAN_ROW_DAYS_MAX = 57


@router.get(
    "/plan-rows",
    operation_id="recipes_list_plan_rows",
    summary="The plan entries of the days ahead, their repeats and named versions",
    responses=problem_responses(*_ERRORS, Code.invalid_input),
)
async def list_plan_rows(
    days: int = 7,
    versions: bool = True,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> PlanRows:
    """``days`` days from the household's today (1 to 57), the repeats they are
    days of, and with ``versions`` what plans naming people are totalled from."""
    if not 1 <= days <= _PLAN_ROW_DAYS_MAX:
        raise ApiError(Code.invalid_input, f"Ask for 1 to {_PLAN_ROW_DAYS_MAX} days.")
    rows = await service.plan_rows(
        found.actor, _household(found), days, versions=versions
    )
    return _plan_rows(rows)


def _plan_rows(rows: service.PlanRowSet) -> PlanRows:
    return PlanRows(
        today=rows.today,
        timezone=rows.timezone,
        plans=[_plan_row(p) for p in rows.plans],
        rules=[_rule_row(r) for r in rows.rules],
        overrides=[_override_row(r) for r in rows.overrides],
        portions=[_portion_row(r) for r in rows.portions],
    )


@router.put(
    "/recipes/{recipe_id}/favourites/me",
    operation_id="recipes_set_favourite",
    summary="Star or unstar a saved recipe for the viewer; a draft is a 409",
    status_code=204,
    responses=problem_responses(
        *_ERRORS, Code.not_found, Code.conflict, Code.invalid_input
    ),
)
async def set_favourite(
    recipe_id: UUID,
    body: FavouriteSet,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Response:
    await service.set_recipe_favourite(
        _db(found), _household(found), found.user_id, str(recipe_id), body.on
    )
    return Response(status_code=204)


@router.post(
    "/recipes/{recipe_id}/mention-ingredients",
    operation_id="recipes_create_mention_ingredient",
    summary="Add the food a step mentions, with the amount and note its step gave",
    status_code=201,
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def create_mention_ingredient(
    recipe_id: UUID,
    body: MentionKey,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> IngredientOut:
    """Any member, as on the web (a warning is advice, not a recipe edit). A food
    no longer flagged, or a saved recipe it would break, is a 422."""
    await _require(found, recipe_id)
    row = await service.add_mentioned_ingredient(
        found.actor, _household(found), str(recipe_id), body.key
    )
    return _ingredient(row)


@router.post(
    "/recipes/{recipe_id}/mention-dismissals",
    operation_id="recipes_create_mention_dismissal",
    summary="Stop warning about a food a step mentions; the ingredients stay",
    status_code=204,
    responses=problem_responses(*_ERRORS, Code.not_found, Code.invalid_input),
)
async def create_mention_dismissal(
    recipe_id: UUID,
    body: MentionKey,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Response:
    await _require(found, recipe_id)
    await service.dismiss_flagged_mention(
        found.actor, _household(found), str(recipe_id), body.key
    )
    return Response(status_code=204)


@router.post(
    "/recipes/{recipe_id}/unresolved-lines/resolve",
    operation_id="recipes_resolve_unresolved_line",
    summary="Make an unreadable import line an ingredient, then clear the line",
    status_code=201,
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.conflict, Code.invalid_input
    ),
)
async def resolve_unresolved_line(
    recipe_id: UUID, body: UnresolvedLineResolve, found: Viewer = _EDITOR
) -> IngredientOut:
    await _require(found, recipe_id)
    if body.food_id is None and not js_trim(body.name or ""):
        raise ApiError(Code.invalid_input, "Enter a food name.")
    try:
        row = await service.resolve_line_as_ingredient(
            found.actor,
            _household(found),
            str(recipe_id),
            body.line,
            food_id=None if body.food_id is None else str(body.food_id),
            name=body.name,
            amount=body.amount,
            unit=body.unit,
            on_similar="create" if body.new_food else "ask",
        )
    except foods.SimilarFoodsError as err:
        raise _similar(err) from err
    await _remember_alias(found, row.food_id, body.remember_alias)
    return _ingredient(row)


@router.post(
    "/recipes/{recipe_id}/unresolved-lines/drop",
    operation_id="recipes_drop_unresolved_line",
    summary="Drop an unreadable import line: the check stops asking about it",
    status_code=204,
    responses=problem_responses(
        *_ERRORS, Code.forbidden, Code.not_found, Code.invalid_input
    ),
)
async def drop_unresolved_line(
    recipe_id: UUID, body: UnresolvedLineDrop, found: Viewer = _EDITOR
) -> Response:
    await _require(found, recipe_id)
    await service.resolve_unresolved_lines(
        _db(found), _household(found), str(recipe_id), [body.line]
    )
    return Response(status_code=204)


@router.get(
    "/fetch-refusals",
    operation_id="recipes_list_fetch_refusals",
    summary="The sites still refusing recipe links (Settings > Household's readers)",
    responses=problem_responses(*_ERRORS),
)
async def list_fetch_refusals(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> FetchRefusalList:
    hosts = await service.list_fetch_refusals(found.actor, _household(found))
    return FetchRefusalList(hosts=hosts)


@router.delete(
    "/fetch-refusals",
    operation_id="recipes_delete_fetch_refusals",
    summary="Forget the sites that refused a recipe link: one host, or all of them",
    responses=problem_responses(*_ERRORS, Code.forbidden, Code.invalid_input),
)
async def delete_fetch_refusals(
    host: str | None = None,
    found: Viewer = _MANAGER,
) -> FetchRefusalsCleared:
    """Owner and admins (Settings > Household's readers). Without ``host`` every
    refusal still in force goes."""
    cleared = await service.clear_fetch_refusals(found.actor, _household(found), host)
    return FetchRefusalsCleared(cleared=cleared)


# ---- the public share view (``GET /s/:token``): no sign-in

# Sent on every answer: the URL is a credential, so it is not indexed, not leaked
# through Referer and not cached (a revoked link stops working at once).
SHARE_HEADERS = {
    "X-Robots-Tag": "noindex",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}
_DEFAULT_SHARE_LIMITER = RateLimiter()


async def _share_budget(request: Request) -> None:
    """The per-IP share budget the web's ``/s/*`` spends: over it is a 429."""
    found = getattr(request.app.state, "rate_limiter", None)
    limiter = found if isinstance(found, RateLimiter) else _DEFAULT_SHARE_LIMITER
    ip = client_ip(request, request.app.state.settings.client_ip_config())
    budget = await limiter.check_share(rate_limit_key_for_ip(ip))
    if not budget.allowed:
        raise ApiError(
            Code.rate_limited,
            headers=(
                *SHARE_HEADERS.items(),
                ("Retry-After", str(budget.retry_after_seconds or 60)),
            ),
        )


@router.get(
    "/share-views/{token}",
    operation_id="recipes_share_view",
    summary="What a share link shows: a recipe or the grocery list (no sign-in)",
    responses=problem_responses(Code.not_found, Code.rate_limited, Code.invalid_input),
)
async def share_view(token: str, request: Request, response: Response) -> ShareViewOut:
    """Anyone holding the link may read it. Every refusal is the same 404: an
    unknown, expired or revoked token, ``mcp-share-links`` off, a deleted recipe or
    a draft; a visitor cannot tell them apart."""
    await _share_budget(request)
    view = await service.load_share_view(token)
    if view is None:
        raise ApiError(Code.not_found, headers=tuple(SHARE_HEADERS.items()))
    response.headers.update(SHARE_HEADERS)
    return ShareViewOut.model_validate(view)


@router.get(
    "/share-views/{token}/document",
    operation_id="recipes_share_document",
    summary="A recipe link's portable recipe document, for another deploy to import",
    responses=problem_responses(Code.not_found, Code.rate_limited, Code.invalid_input),
    response_model_exclude_unset=True,
)
async def share_document(
    token: str, request: Request, response: Response
) -> ShareDocumentOut:
    """The web's ``/s/:token.json``. Recipe links only; the same rate limit, flag
    check, headers and single 404 as the share view, so a grocery-list link, a
    recipe outside the document's bounds and every refusal of the view look alike."""
    await _share_budget(request)
    document = await service.load_share_document(token)
    if document is None:
        raise ApiError(Code.not_found, headers=tuple(SHARE_HEADERS.items()))
    response.headers.update(SHARE_HEADERS)
    return ShareDocumentOut.model_validate(document)
