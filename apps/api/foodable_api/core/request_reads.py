"""Reads one view makes for one person more than once, read once.

The shell lists the household's fridge, grocery lines, dismissals and weigh-ins
for the notices it brings up to date and again for the notices it shows, and the
members for the sync and for its own count. Inside ``request_reads(actor,
household_id)`` the first read of each is kept, and the next asks for it by name.

What keeps it safe:

- The memo lives in a ``ContextVar`` set and reset by the ``with``, and is
  emptied on the way out; nothing is kept at module level or between requests.
- It is for one person in one household (``UserActor`` and its household id). A
  ``HouseholdActor`` (a job, a bot), the ``SystemActor`` (which reads past row
  level security) and any other person or household neither read from it nor
  write to it: they read the database as they always did.
- It holds only what the view reads while nothing it writes could change it (the
  shell's sync writes ``notifications`` and nothing here). A view that writes
  anything it keeps must not keep it. Notifications and notification
  preferences are never kept: the bell reads them after the sync's writes.
- Each asker gets its own list; the rows in it are shared, so nothing may change
  one.
"""

from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from foodable_api.core.actor import Actor, UserActor


@dataclass(slots=True)
class _Scope:
    actor: UserActor
    household_id: str
    kept: dict[str, Any] = field(default_factory=dict[str, Any])


_scope: ContextVar[_Scope | None] = ContextVar("request_reads", default=None)

MEMBERS = "members"
FRIDGE_ITEMS = "fridge_items"
GROCERY_LINES = "grocery_lines"
GROCERY_CONTEXT = "grocery_context"
DISMISSALS = "dismissals"
WEIGH_INS = "weigh_ins"


@contextmanager
def request_reads(actor: Actor, household_id: str) -> Generator[None]:
    """Inside, reads made as ``actor`` in ``household_id`` are kept (a person's
    only; any other actor reads as outside)."""
    if not isinstance(actor, UserActor):
        yield
        return
    scope = _Scope(actor, household_id)
    token = _scope.set(scope)
    try:
        yield
    finally:
        _scope.reset(token)
        scope.kept.clear()


def _mine(actor: Actor, household_id: str) -> _Scope | None:
    scope = _scope.get()
    if scope is None or actor != scope.actor or household_id != scope.household_id:
        return None
    return scope


def _recall(actor: Actor, household_id: str, name: str) -> tuple[bool, Any]:
    scope = _mine(actor, household_id)
    if scope is None or name not in scope.kept:
        return False, None
    return True, scope.kept[name]


def _keep(actor: Actor, household_id: str, name: str, found: Any) -> None:
    scope = _mine(actor, household_id)
    if scope is not None:
        scope.kept[name] = found


async def once_list[T](
    actor: Actor,
    household_id: str,
    name: str,
    read: Callable[[], Awaitable[list[T]]],
) -> list[T]:
    """``read()``'s list, or the one an earlier ask kept (as a new list)."""
    hit, kept = _recall(actor, household_id, name)
    if hit:
        return list(kept)
    found = await read()
    _keep(actor, household_id, name, tuple(found))
    return found


async def once_one[T](
    actor: Actor, household_id: str, name: str, read: Callable[[], Awaitable[T]]
) -> T:
    """``read()``'s value, or the one an earlier ask kept: an immutable one."""
    hit, kept = _recall(actor, household_id, name)
    if hit:
        return kept
    found = await read()
    _keep(actor, household_id, name, found)
    return found
