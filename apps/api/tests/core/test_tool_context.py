"""core/tool_context.py: whom a tool acts for, ported 1:1 from ``createToolContext``.

Each refusal text is the TypeScript server's, as P2 recorded it (``log_water#4`` to
``#13``, ``get_water#6``, ``set_timezone#5``, ``set_household_rules#2``/``#3``), and
each lookup runs against the real schema as the caller, so row level security has its
say as it does on the Bun server.
"""

from typing import Annotated, Any, ClassVar

import pytest
from pydantic import ValidationError

from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.errors import ApiError
from foodable_api.core.guard import ToolCaller
from foodable_api.core.tool_context import PersonArgs, ToolArgs, ToolContext
from foodable_api.core.zod import CoerceNumber
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
    seed_household,
)
from tests.support.bun_eval import bun_eval

UNKNOWN_ID = "00000000-0000-4000-8000-0100000186a0"
OTHERS = (
    "An agent can only add, change or delete the entries of the person it acts for. "
    "Nothing was changed. Ask Max to do it, or their agent."
)
SHARED = " On the household's shared connection that person is the household owner."


def person(user_id: str, household_id: str | None = HOUSEHOLD_ID) -> ToolContext:
    return ToolContext(ToolCaller(UserActor(user_id, household_id), "Claude"))


def household() -> ToolContext:
    return ToolContext(ToolCaller(HouseholdActor(HOUSEHOLD_ID)))


async def refusal(awaitable: object) -> str:
    with pytest.raises(ApiError) as caught:
        await awaitable  # type: ignore[misc]
    return str(caught.value.detail)


@pytest.fixture
def seeded(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    return real_db


# ---- actor_user_id: what a user_id argument resolves to ----


async def test_a_person_acts_for_themselves_with_or_without_naming_themselves(
    seeded: RealDb,
) -> None:
    assert await person(OWNER_ID).actor_user_id(None) == OWNER_ID
    assert await person(OWNER_ID).actor_user_id(OWNER_ID) == OWNER_ID


async def test_a_person_naming_someone_else_on_a_write_is_refused(
    seeded: RealDb,
) -> None:
    text = await refusal(person(OWNER_ID).actor_user_id(MEMBER_ID, "write"))
    assert text == "user_id must match the signed-in user"


async def test_a_person_reads_a_peer_in_their_household_and_nobody_else(
    seeded: RealDb,
) -> None:
    assert await person(MEMBER_ID).actor_user_id(OWNER_ID, "read") == OWNER_ID
    for outsider in (OTHER_OWNER_ID, LONER_ID, UNKNOWN_ID):
        text = await refusal(person(OWNER_ID).actor_user_id(outsider, "read"))
        assert text == "not a household member"


async def test_the_household_token_must_name_a_member_of_its_household(
    seeded: RealDb,
) -> None:
    text = await refusal(household().actor_user_id(None))
    assert text == (
        "This household token has no default user. "
        "Pass user_id set to a household member."
    )
    assert await household().actor_user_id(MEMBER_ID, "read") == MEMBER_ID
    for outsider in (OTHER_OWNER_ID, LONER_ID, UNKNOWN_ID):
        assert await refusal(household().actor_user_id(outsider)) == (
            "not a household member"
        )


# ---- own_person_id and write_user_id: a write lands on the acting person only ----


async def test_a_write_for_oneself_passes_in_any_letter_case(seeded: RealDb) -> None:
    assert await person(OWNER_ID).own_person_id(OWNER_ID.upper()) == OWNER_ID
    assert await household().own_person_id(OWNER_ID.upper()) == OWNER_ID


async def test_a_write_for_another_member_names_them_in_the_refusal(
    seeded: RealDb,
) -> None:
    assert await refusal(person(OWNER_ID).own_person_id(MEMBER_ID)) == OTHERS
    # The household token acts for the owner, and says so.
    assert await refusal(household().own_person_id(MEMBER_ID)) == OTHERS + SHARED


async def test_a_write_for_someone_outside_the_household_is_not_a_member(
    seeded: RealDb,
) -> None:
    for outsider in (OTHER_OWNER_ID, LONER_ID, UNKNOWN_ID):
        assert await refusal(person(OWNER_ID).own_person_id(outsider)) == (
            "not a household member"
        )


async def test_target_member_and_user_id_must_agree(seeded: RealDb) -> None:
    text = await refusal(person(OWNER_ID).write_user_id(OWNER_ID, MEMBER_ID))
    assert text == "target_member must match user_id when both are set"
    assert await person(OWNER_ID).write_user_id(None, OWNER_ID) == OWNER_ID
    assert await refusal(person(OWNER_ID).write_user_id(None, MEMBER_ID)) == OTHERS


async def test_a_household_write_must_name_the_owner(seeded: RealDb) -> None:
    assert await household().write_user_id(OWNER_ID, None) == OWNER_ID
    assert await refusal(household().write_user_id(MEMBER_ID, None)) == (
        OTHERS + SHARED
    )
    assert await refusal(household().write_user_id(LONER_ID, None)) == (
        "not a household member"
    )
    # A person's token refuses another user_id before it looks anyone up.
    assert await refusal(person(OWNER_ID).write_user_id(MEMBER_ID, None)) == (
        "user_id must match the signed-in user"
    )


# ---- the caller's household, and what the acting person may do ----


async def test_a_person_with_no_household_is_not_a_member(seeded: RealDb) -> None:
    loner = person(LONER_ID, None)
    for call in (
        loner.caller_household_id(),
        loner.caller_manager_household_id(),
        loner.acting_person(),
        loner.own_person_id(OWNER_ID),
    ):
        assert await refusal(call) == "not a household member"


async def test_only_a_manager_is_a_manager(seeded: RealDb) -> None:
    assert await person(ADMIN_ID).caller_manager_household_id() == HOUSEHOLD_ID
    assert await household().caller_manager_household_id() == HOUSEHOLD_ID
    assert await refusal(person(MEMBER_ID).caller_manager_household_id()) == (
        "only the household owner or an admin may call this"
    )


async def test_require_can_says_why_in_the_permission_rules_words(
    seeded: RealDb,
) -> None:
    await person(ADMIN_ID).require_can("stores.manage")
    await person(ADMIN_ID).require_can("rules.edit_person", MEMBER_ID)
    await person(MEMBER_ID).require_can("rules.edit_person", MEMBER_ID)
    assert await refusal(person(MEMBER_ID).require_can("stores.manage")) == (
        "Only the household owner or an admin can do that."
    )
    assert await refusal(
        person(MEMBER_ID).require_can("rules.edit_person", OWNER_ID)
    ) == ("You can only edit your own rules.")
    assert await refusal(
        person(ADMIN_ID).require_can("rules.edit_person", OTHER_OWNER_ID)
    ) == ("not a household member")


async def test_the_household_token_acts_as_the_owner(seeded: RealDb) -> None:
    acting = await household().caller_actor()
    assert (acting.user_id, acting.role, acting.is_owner) == (OWNER_ID, "owner", True)
    admin = await person(ADMIN_ID).caller_actor()
    assert (admin.role, admin.is_owner, admin.household_id) == (
        "admin",
        False,
        HOUSEHOLD_ID,
    )


async def test_members_are_checked_against_the_callers_household(
    seeded: RealDb,
) -> None:
    assert await person(MEMBER_ID).require_household_member_id(OWNER_ID) == OWNER_ID
    assert await refusal(
        person(MEMBER_ID).require_household_member_id(OTHER_OWNER_ID)
    ) == ("not a household member")
    assert await person(OWNER_ID).require_recipe_person_id(MEMBER_ID) == MEMBER_ID
    assert await refusal(person(ADMIN_ID).require_recipe_person_id(MEMBER_ID)) == (
        OTHERS
    )


async def test_a_malformed_user_id_fails_the_lookup_in_the_bun_apps_words(
    seeded: RealDb,
) -> None:
    """``getHouseholdMembership``'s ``Failed to load household membership: <message>``,
    with Postgres's primary message only (no CONTEXT line naming the bound value)."""
    with pytest.raises(RuntimeError) as caught:
        await person(OWNER_ID).actor_user_id("nope", "read")
    assert str(caught.value) == (
        'Failed to load household membership: invalid input syntax for type uuid: "nope"'
    )


def test_a_refused_null_is_named_null_as_zod_names_it() -> None:
    # Council r3 (C110): zod says "received null" for an optional string sent as null.
    with pytest.raises(ValidationError) as caught:
        PersonArgs.model_validate({"user_id": None})
    assert "Invalid input: expected string, received null" in str(caught.value)


class _Coerced(ToolArgs):
    NULLABLE: ClassVar[frozenset[str]] = frozenset({"cleared"})

    amount: Annotated[float, CoerceNumber(ge=0)] | None = None
    portions: Annotated[float, CoerceNumber(gt=0)] | None = None
    cleared: Annotated[float, CoerceNumber(ge=0)] | None = None


def test_null_for_an_optional_coerced_number_is_zero_as_zod_reads_it() -> None:
    # z.coerce.number().optional() reads null as Number(null), 0; .nullable() keeps it.
    got = bun_eval(
        """const { z } = await import("zod");
        const schema = z.object({
            amount: z.coerce.number().min(0).optional(),
            portions: z.coerce.number().positive().optional(),
            cleared: z.coerce.number().min(0).nullable().optional(),
        });
        return input.map((v) => {
            const r = schema.safeParse(v);
            return r.success ? r.data : r.error.issues.map((i) => i.path.join("."));
        });""",
        [{"amount": None}, {"portions": None}, {"cleared": None}],
    )
    mine: list[Any] = []
    for value in ({"amount": None}, {"portions": None}, {"cleared": None}):
        try:
            mine.append(_Coerced.model_validate(value).model_dump(exclude_unset=True))
        except ValidationError as error:
            mine.append([str(e["loc"][0]) for e in error.errors()])
    assert mine == got == [{"amount": 0}, ["portions"], {"cleared": None}]
