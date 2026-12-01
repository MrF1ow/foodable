"""The flags contract: what Settings > Flags reads and writes."""

from typing import Literal

from pydantic import BaseModel, ConfigDict


class FlagState(BaseModel):
    """One flag as the owner sees it."""

    name: str
    scopes: list[Literal["ui", "api"]]
    kind: Literal["temporary", "kill-switch"]
    unit: Literal["user", "household"]
    why: str
    fallback: bool
    value: bool
    # Whether the owner set it (a row) or it is on its fallback.
    is_set: bool
    updated_at: str | None
    updated_by: str | None


class FlagList(BaseModel):
    flags: list[FlagState]


class FlagUpdate(BaseModel):
    model_config = ConfigDict(strict=True)

    value: bool
