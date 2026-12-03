"""Removing a person: every domain's part of it, in one transaction (Q74).

A person leaves in two ways: they delete their own account (``delete_account``), or
the owner removes them from the household. Either way their login and their own data
go, and the household's shared data stays. Their own data lives in many domains
(water, weight, the profile, later meals and recipe portions), and a domain never
reaches another's repository (I2), so each domain that holds a person's rows gives a
``PersonRemoval`` hook in the registry (``registry.Domain.person_removal``), and the
household service runs them all, in the order TS's removal takes its locks:

1. every ``before_lock`` stage, in registry order: what must happen before any of the
   person's rows are locked;
2. the member row (``for update``), when the owner removes someone
   (``removeHouseholdMemberAccount`` locks it first too);
3. every ``deletes`` step, in ``REMOVAL_ORDER``, the order of ``deleteAllUserData``'s
   statements, whatever domain gives it (steps of one table keep registry order);
4. every ``before_user`` stage, in registry order: what ``deleteAuthUser`` does just
   before it deletes the ``users`` row (the recipes domain waits for any align of a
   recipe the person has a version of, P12: an align holds the person's version rows
   and then needs their ``users`` row, so without it the two wait on each other);
5. the ``users`` row itself, last, with what cascades from it.

Taking the locks in TS's order means a removal on this server and the same removal
on the TS server at once wait on each other, as two TS removals do, instead of
deadlocking (a ``users`` row locked first, as before, deadlocked with TS's children
first, ``users`` last). A step for a table outside ``REMOVAL_ORDER`` is refused when
installed, so a new domain places its table there on purpose.

All of it runs in one transaction: a stage that raises rolls the whole removal back.

``create_app`` installs the hooks of the domains it was built with (``install``), so
the household service finds them without importing the registry (which imports it).
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from psycopg import sql

from foodable_api.core.db import Tx, failing_as

type Stage = Callable[[Tx, str], Awaitable[None]]
"""One stage of a removal: the open transaction and the person's user id."""


REMOVAL_ORDER: tuple[str, ...] = (
    "tool_analytics",
    "water_log",
    "weight_log",
    "nutrition_goals",
    "profiles",
    "recipe_portions",
    "meals",
    "oauth_tokens",
    "refresh_tokens",
    "auth_codes",
)
"""The tables whose rows ``deleteAllUserData`` deletes one by one, in its order
(``apps/server/src/db/nutrition.ts``); every other table of the person's goes with
the ``users`` row by its ``on delete cascade`` key, last, in both servers."""


@dataclass(frozen=True, slots=True)
class RowsDelete:
    """One table's part of a removal: ``stage`` deletes the person's rows there."""

    table: str
    stage: Stage


def person_rows(table: str, context: str) -> RowsDelete:
    """``deleteUserRows``: the person's rows of ``table`` go, a failure worded
    ``Failed to <context>: …``."""
    statement = sql.SQL("delete from public.{} where user_id = %s").format(
        sql.Identifier(table)
    )

    async def stage(tx: Tx, user_id: str) -> None:
        with failing_as(context):
            await tx.execute(statement, (user_id,))

    return RowsDelete(table, stage)


@dataclass(frozen=True, slots=True)
class PersonRemoval:
    """A domain's part in removing a person; any part may be left out."""

    before_lock: Stage | None = None
    deletes: tuple[RowsDelete, ...] = ()
    before_user: Stage | None = None


@dataclass(frozen=True, slots=True)
class NamedRemoval:
    """A hook with the domain it came from, in registry order."""

    domain: str
    hook: PersonRemoval


class HooksNotInstalledError(RuntimeError):
    pass


_installed: tuple[NamedRemoval, ...] | None = None


def ordered_deletes(hooks: Sequence[NamedRemoval]) -> list[RowsDelete]:
    """Every hook's ``deletes`` in ``REMOVAL_ORDER`` (step 3); ``ValueError`` for a
    table outside it."""
    steps = [step for named in hooks for step in named.hook.deletes]
    for step in steps:
        if step.table not in REMOVAL_ORDER:
            raise ValueError(
                f"{step.table} is not in REMOVAL_ORDER: place it where TS's "
                "deleteAllUserData deletes it, so both servers lock in one order."
            )
    return sorted(steps, key=lambda step: REMOVAL_ORDER.index(step.table))


def install(hooks: Sequence[NamedRemoval]) -> None:
    """The hooks of the app's domains, in registry order (``main.create_app``)."""
    global _installed
    ordered_deletes(hooks)
    _installed = tuple(hooks)


def installed() -> tuple[NamedRemoval, ...]:
    """The installed hooks. Refused when none were installed: a removal that ran
    without them would leave the person's rows in every other domain behind."""
    if _installed is None:
        raise HooksNotInstalledError(
            "No person-removal hooks are installed: build the app with create_app, "
            "or pass the hooks to the removal."
        )
    return _installed


async def run_removal(
    tx: Tx,
    user_id: str,
    hooks: Sequence[NamedRemoval],
    lock: Callable[[Tx], Awaitable[None]] | None = None,
) -> None:
    """Steps 1 to 4 above inside ``tx``; the caller deletes the ``users`` row."""
    steps = ordered_deletes(hooks)
    for named in hooks:
        if named.hook.before_lock is not None:
            await named.hook.before_lock(tx, user_id)
    if lock is not None:
        await lock(tx)
    for step in steps:
        await step.stage(tx, user_id)
    for named in hooks:
        if named.hook.before_user is not None:
            await named.hook.before_user(tx, user_id)
