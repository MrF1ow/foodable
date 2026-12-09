"""Who a tool acts for, and on whom it may act: the person rules of every MCP tool.

A port of ``createToolContext`` (``apps/server/src/mcp/shared.ts``) and
``resolveActorUserId`` (``household.ts``), with the same refusal texts, so an agent is
told the same thing by either server. Every lookup runs as the caller's actor, so row
level security sees what the TypeScript server's lookups saw.

* ``actor_user_id`` resolves a ``user_id`` argument: a person's token acts for
  itself (a read may name a peer in the same household); the household token must
  name a member.
* ``own_person_id`` is the one rule for a person-scoped write: it lands on the person
  the agent acts for, and on nobody else. ``write_user_id`` is the same rule for a
  tool that takes ``user_id`` and ``target_member``.
* ``require_can`` asks ``core/permissions.can`` for the acting person.

The caller reaches a tool handler through ``core/mcp.current_caller``.
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, ClassVar, Literal

from pydantic import BaseModel, model_validator

from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.analytics import Outcome, with_analytics
from foodable_api.core.db import error_message, run
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.guard import (
    NotAMemberError,
    Person,
    ToolCaller,
    acting_person,
    other_person_refusal_text,
)
from foodable_api.core.mcp import current_caller
from foodable_api.core.permissions import Denied, Target, can
from foodable_api.core.zod import JSON_NULL, ZodString, coerces, optional_coerce

NOT_A_MEMBER = "not a household member"
OAUTH_USER_MISMATCH = "user_id must match the signed-in user"
HOUSEHOLD_HAS_NO_DEFAULT_USER = (
    "This household token has no default user. Pass user_id set to a household member."
)
TARGET_MEMBER_MISMATCH = "target_member must match user_id when both are set"
NOT_A_MANAGER = "only the household owner or an admin may call this"

type Intent = Literal["read", "write"]

# What an explicit JSON null is turned into before validation: no type accepts it, so
# the argument is refused at its own path, as zod refuses null for ``.optional()``.
_NULL = JSON_NULL


class ToolArgs(BaseModel):
    """A tool's arguments, read as zod's ``z.object`` reads them: an optional
    argument may be left out but not sent as ``null``, unless it is one of
    ``NULLABLE`` (zod's ``.nullable()``)."""

    NULLABLE: ClassVar[frozenset[str]] = frozenset()

    @model_validator(mode="before")
    @classmethod
    def _refuse_null(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        given: dict[str, Any] = data  # pyright: ignore[reportUnknownVariableType]
        # A ``z.coerce`` field reads null as a value (``Number(null)`` is 0).
        refusing = {
            (field.alias or name)
            for name, field in cls.model_fields.items()
            if name not in cls.NULLABLE and not coerces(field.metadata)
        }
        # ``z.coerce.number().optional()`` reads null as ``Number(null)``, 0.
        zero = {
            (field.alias or name)
            for name, field in cls.model_fields.items()
            if name not in cls.NULLABLE and optional_coerce(field.annotation)
        }
        return {
            key: 0
            if value is None and key in zero
            else _NULL
            if value is None and key in refusing
            else value
            for key, value in given.items()
        }


class PersonArgs(ToolArgs):
    """``personSchema``: the member to act as (required for the household token by
    its recorded schema, optional for a person's own)."""

    user_id: Annotated[str, ZodString(min=1)] | None = None


class NutritionWriteArgs(PersonArgs):
    """``nutritionWriteSchema``: a person-scoped write, which may also name the
    person it is for."""

    target_member: Annotated[str, ZodString(min=1)] | None = None


def refused(text: str) -> ApiError:
    """A refusal the agent reads as ``Error: <text>``."""
    return ApiError(Code.forbidden, text)


@dataclass(frozen=True, slots=True)
class Membership:
    user_id: str
    household_id: str
    role: str
    display_name: str


@dataclass(frozen=True, slots=True)
class CallerActor:
    user_id: str
    role: str
    is_owner: bool
    household_id: str


class ToolContext:
    """The person rules for one call, read from its caller alone."""

    def __init__(self, caller: ToolCaller) -> None:
        self.caller = caller

    @property
    def actor(self) -> UserActor | HouseholdActor:
        return self.caller.actor

    @property
    def is_household(self) -> bool:
        return isinstance(self.caller.actor, HouseholdActor)

    async def analytics[T](
        self,
        tool_name: str,
        handler: Callable[[], Awaitable[T]],
        *,
        args: Mapping[str, Any] | None = None,
        outcome: Outcome[T] | None = None,
    ) -> Any:
        """``withAnalytics`` for this caller: one ``tool_analytics`` row, and a
        raised error answered as ``Error: <message>``."""
        return await with_analytics(
            tool_name, handler, actor=self.actor, args=args, outcome=outcome
        )

    async def membership(
        self, user_id: str, household_id: str | None = None
    ) -> Membership | None:
        """``getHouseholdMembership``: the person's row, in ``household_id`` when
        given, as the caller sees it."""
        query = (
            "select user_id, household_id, role, display_name "
            "from public.household_members where user_id = %s"
        )
        params: tuple[str, ...] = (user_id,)
        if household_id is not None:
            query += " and household_id = %s"
            params = (user_id, household_id)
        try:
            async with run(self.actor) as tx:
                row = await tx.maybe_one(query, params, "load household membership")
        except Exception as error:
            raise RuntimeError(
                f"Failed to load household membership: {error_message(error)}"
            ) from error
        if row is None:
            return None
        return Membership(
            user_id=str(row["user_id"]),
            household_id=str(row["household_id"]),
            role=str(row["role"]),
            display_name=str(row["display_name"]),
        )

    async def _member_of(self, user_id: str, household_id: str) -> Membership:
        found = await self.membership(user_id, household_id)
        if found is None or found.household_id != household_id:
            raise refused(NOT_A_MEMBER)
        return found

    async def actor_user_id(
        self, requested: str | None, intent: Intent = "write"
    ) -> str:
        """The person a ``user_id`` argument names, once the caller may name them."""
        actor = self.actor
        if isinstance(actor, UserActor):
            if requested is None or requested == actor.user_id:
                return actor.user_id
            if intent == "write":
                raise refused(OAUTH_USER_MISMATCH)
            viewer = await self.membership(actor.user_id)
            subject = await self.membership(requested)
            if (
                viewer is None
                or subject is None
                or viewer.household_id != subject.household_id
            ):
                raise refused(NOT_A_MEMBER)
            return requested
        if requested is None:
            raise refused(HOUSEHOLD_HAS_NO_DEFAULT_USER)
        await self._member_of(requested, actor.household_id)
        return requested

    async def caller_household_id(self) -> str:
        actor = self.actor
        if isinstance(actor, HouseholdActor):
            return actor.household_id
        member = await self.membership(actor.user_id)
        if member is None:
            raise refused(NOT_A_MEMBER)
        return member.household_id

    async def caller_manager_household_id(self) -> str:
        actor = self.actor
        if isinstance(actor, HouseholdActor):
            return actor.household_id
        member = await self.membership(actor.user_id)
        if member is None:
            raise refused(NOT_A_MEMBER)
        if not can(member.user_id, member.role, "household.manage").ok:
            raise refused(NOT_A_MANAGER)
        return member.household_id

    async def acting_person(self) -> Person:
        """The signed-in member, or the owner for the household token."""
        try:
            return await acting_person(self.actor)
        except NotAMemberError as error:
            raise refused(NOT_A_MEMBER) from error

    async def own_person_id(self, person_id: str) -> str:
        """``person_id`` when it is the person the agent acts for; refused otherwise."""
        actor = self.actor
        # The common case on a person's token, with no lookup. Ids arrive in any
        # letter case; Postgres compares uuids case-insensitively, so this does too.
        if isinstance(actor, UserActor) and person_id.lower() == actor.user_id.lower():
            return actor.user_id
        person = await self.acting_person()
        if person_id.lower() == person.user_id.lower():
            return person.user_id
        other = await self._member_of(person_id, person.household_id)
        # Postgres reads other spellings of a uuid; the row found is the acting
        # person's own when the stored ids match.
        if other.user_id == person.user_id:
            return person.user_id
        raise refused(other_person_refusal_text(other.display_name, self.is_household))

    async def write_user_id(
        self, requested: str | None, target_member: str | None
    ) -> str:
        if target_member is not None:
            if requested is not None and requested != target_member:
                raise refused(TARGET_MEMBER_MISMATCH)
            return await self.own_person_id(target_member)
        return await self.own_person_id(await self.actor_user_id(requested, "write"))

    async def require_household_member_id(self, member_id: str) -> str:
        await self._member_of(member_id, await self.caller_household_id())
        return member_id

    async def require_acting_member_id(self, member_id: str) -> str:
        return await self.own_person_id(member_id)

    async def require_recipe_person_id(self, member_id: str) -> str:
        person = await self.acting_person()
        if member_id.lower() == person.user_id.lower():
            return person.user_id
        member = await self._member_of(member_id, person.household_id)
        if member.user_id == person.user_id:
            return person.user_id
        if not can(
            person.user_id,
            person.role,
            "recipe.edit_person",
            Target(user_id=member.user_id),
        ).ok:
            raise refused(
                other_person_refusal_text(member.display_name, self.is_household)
            )
        return member.user_id

    async def require_can(self, action: str, member_id: str | None = None) -> None:
        person = await self.acting_person()
        target: Target | None = None
        if member_id is not None:
            member = await self._member_of(member_id, person.household_id)
            target = Target(user_id=member.user_id)
        verdict = can(person.user_id, person.role, action, target)
        if isinstance(verdict, Denied):
            raise refused(verdict.reason)

    async def caller_actor(self) -> CallerActor:
        person = await self.acting_person()
        return CallerActor(
            user_id=person.user_id,
            role=person.role,
            is_owner=can(person.user_id, person.role, "household.owner_only").ok,
            household_id=person.household_id,
        )


def current_context() -> ToolContext:
    """The person rules for the tool call being served (``core/mcp.current_caller``)."""
    return ToolContext(current_caller())
