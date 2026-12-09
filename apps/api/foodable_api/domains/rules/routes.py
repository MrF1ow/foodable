"""``/api/v1/rules``: the household's store rules and each member's rules,
allergens and dislikes (Settings > Household, and a store's page)."""

from uuid import UUID

from fastapi import APIRouter, Depends, Response

from foodable_api.core.auth.viewer import Viewer, member_viewer, require_action
from foodable_api.core.errors import ApiError, Code, problem_responses
from foodable_api.core.permissions import Denied, Target, can
from foodable_api.domains.rules import service
from foodable_api.domains.rules.schemas import (
    Allergen,
    AllergenCreate,
    Dislike,
    DislikeCreate,
    HouseholdRules,
    PersonRowKind,
    PersonRule,
    RuleCreate,
    StoreRule,
)

router = APIRouter(prefix="/api/v1/rules", tags=["rules"])

_ERRORS = (Code.unauthenticated, Code.no_household)
_MANAGER = require_action("stores.manage")
_PERSON_ERRORS = (*_ERRORS, Code.forbidden, Code.not_found)


def _household(found: Viewer) -> str:
    if found.household_id is None:  # member_viewer lets no such viewer through
        raise ApiError(Code.no_household)
    return found.household_id


async def _person(found: Viewer, user_id: UUID) -> tuple[str, str]:
    """``(household, person)`` once the viewer may edit that person's rules: their
    own, or anyone's in the household for an owner or admin."""
    household_id = _household(found)
    person = str(user_id)
    if not await service.member_in_household(found.actor, household_id, person):
        raise ApiError(Code.not_found, "That person is not in this household.")
    verdict = can(found.user_id, found.role, "rules.edit_person", Target(person))
    if isinstance(verdict, Denied):
        raise ApiError(Code.forbidden, verdict.reason)
    return household_id, person


@router.get(
    "",
    operation_id="rules_get_household_rules",
    summary="The household's store rules and each member's rules",
    responses=problem_responses(*_ERRORS),
)
async def get_household_rules(
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> HouseholdRules:
    return await service.household_rules(found.actor, _household(found))


@router.post(
    "/stores/{store_id}/rules",
    operation_id="rules_create_store_rule",
    summary="Add a rule to one of the household's stores (owner or admin)",
    status_code=201,
    responses=problem_responses(*_PERSON_ERRORS, Code.invalid_input),
)
async def create_store_rule(
    store_id: UUID,
    body: RuleCreate,
    found: Viewer = _MANAGER,
) -> StoreRule:
    household_id = _household(found)
    if not await service.store_in_household(found.actor, household_id, str(store_id)):
        raise ApiError(Code.not_found, "Unknown store.")
    return StoreRule.model_validate(
        await service.add_store_rule(
            found.actor, household_id, str(store_id), body.body
        )
    )


@router.post(
    "/members/{user_id}/rules",
    operation_id="rules_create_person_rule",
    summary="Add a rule for a member",
    status_code=201,
    responses=problem_responses(*_PERSON_ERRORS, Code.invalid_input),
)
async def create_person_rule(
    user_id: UUID,
    body: RuleCreate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> PersonRule:
    household_id, person = await _person(found, user_id)
    return PersonRule.model_validate(
        await service.add_person_rule(found.actor, household_id, person, body.body)
    )


@router.post(
    "/members/{user_id}/allergens",
    operation_id="rules_create_allergen",
    summary="Add an allergen for a member",
    status_code=201,
    responses=problem_responses(*_PERSON_ERRORS, Code.invalid_input),
)
async def create_allergen(
    user_id: UUID,
    body: AllergenCreate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Allergen:
    household_id, person = await _person(found, user_id)
    return Allergen.model_validate(
        await service.add_allergen(
            found.actor, household_id, person, body.allergen, body.other_label
        )
    )


@router.post(
    "/members/{user_id}/dislikes",
    operation_id="rules_create_dislike",
    summary="Add a food a member dislikes",
    status_code=201,
    responses=problem_responses(*_PERSON_ERRORS, Code.invalid_input),
)
async def create_dislike(
    user_id: UUID,
    body: DislikeCreate,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Dislike:
    household_id, person = await _person(found, user_id)
    return Dislike.model_validate(
        await service.add_dislike(found.actor, household_id, person, body.display_name)
    )


@router.delete(
    "/members/{user_id}/{kind}/{row_id}",
    operation_id="rules_delete_person_row",
    summary="Remove one of a member's rules, allergens or dislikes",
    status_code=204,
    responses=problem_responses(*_PERSON_ERRORS, Code.invalid_input),
)
async def delete_person_row(
    user_id: UUID,
    kind: PersonRowKind,
    row_id: UUID,
    found: Viewer = Depends(member_viewer),  # noqa: B008
) -> Response:
    household_id, person = await _person(found, user_id)
    await service.remove_person_row(
        found.actor, kind, household_id, person, str(row_id)
    )
    return Response(status_code=204)
