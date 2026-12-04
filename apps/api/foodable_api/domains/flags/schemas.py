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
    # The value the app uses for this viewer: the environment's when it decides the
    # flag, else the owner's row, else the fallback.
    value: bool
    # Whether the owner set it (a row) or it is on its fallback.
    is_set: bool
    # Whether ``FOODABLE_FLAGS`` decides it, over the owner's row (a local stack's
    # overlay); the page then shows a switch that cannot change it as held.
    set_by_environment: bool
    updated_at: str | None
    updated_by: str | None


class FlagList(BaseModel):
    flags: list[FlagState]


class FlagUpdate(BaseModel):
    model_config = ConfigDict(strict=True)

    value: bool
