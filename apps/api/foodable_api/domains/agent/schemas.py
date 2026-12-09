"""What ``/api/v1/agent`` sends."""

from typing import Literal

from pydantic import BaseModel


class AgentAction(BaseModel):
    """One change an agent made, as Recent changes lists it (no snapshot)."""

    id: str
    # None: the household token made it (it acts as the owner).
    member_id: str | None
    connection: str
    tool: str
    summary: str
    created_at: str
    undo_expires_at: str
    undone_at: str | None
    # The change can still be put back (not undone, inside its 24 hours, recorded).
    can_undo: bool
    # The signed-in member may be the one to put it back: the owner, or the member
    # the agent acted as (``mayUndoAgentAction``).
    may_undo: bool


class AgentActionList(BaseModel):
    actions: list[AgentAction]


class Undone(BaseModel):
    status: Literal["undone"]
    message: str
