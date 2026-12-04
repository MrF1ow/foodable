"""The household's agent activity and its undo, read and run through
``core/guard.py`` (``listAgentActions``, ``undoAgentAction``)."""

from dataclasses import asdict

from foodable_api.core import guard
from foodable_api.core.actor import UserActor
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.permissions import can

# How many changes Settings > AI connections lists (``AI_ACTIVITY_LIMIT``).
ACTIVITY_LIMIT = 50

# A refused undo, as Settings > AI connections answers it: an unknown change is
# not found, every other refusal a conflict (the web relays the status).
_REFUSED_CODE = {
    "not_found": Code.not_found,
    "already_undone": Code.conflict,
    "expired": Code.conflict,
    "not_undoable": Code.conflict,
    "conflict": Code.conflict,
}


def may_undo(member_id: str | None, user_id: str, role: str | None) -> bool:
    """``mayUndoAgentAction``: the owner may undo any change, a member the ones an
    agent made as them."""
    return can(user_id, role, "agents.undo_any").ok or (
        member_id is not None and member_id == user_id
    )


async def activity(actor: UserActor, role: str | None) -> list[dict[str, object]]:
    entries = await guard.list_agent_actions(actor, limit=ACTIVITY_LIMIT)
    return [
        {
            **{k: v for k, v in asdict(e).items() if k != "household_id"},
            "may_undo": may_undo(e.member_id, actor.user_id, role),
        }
        for e in entries
    ]


async def undo(household_id: str, user_id: str, action_id: str) -> str:
    """Puts the change back as the member the agent acted as, all or nothing; a
    refusal raises with the sentence the page shows."""
    result = await guard.undo_agent_action(household_id, user_id, action_id)
    if result.status != "undone":
        raise ApiError(_REFUSED_CODE[result.status], result.message)
    return result.message
