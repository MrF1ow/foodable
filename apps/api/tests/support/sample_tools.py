"""Sample tools for the mechanism tests: real recorded schemas, nothing real behind them.

Each sample is built from what P2 recorded for that tool in the TypeScript server:
``domains/<domain>/tool_schemas.json`` (the input and output schema per token kind) and
the tool's own golden (its title, description, annotations and ``_meta``). The tools
live in tests only; the production registry is empty until P7.
"""

import json
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field

from foodable_api.core.errors import ApiError, Code
from foodable_api.core.mcp import RecordedTool, load_tool_schemas
from foodable_api.registry import Domain

GOLDENS = Path(__file__).parent.parent / "parity" / "goldens"
VIEWERS = ("household", "owner", "admin", "member", "flags-off")


def golden(tool: str) -> dict[str, Any]:
    return json.loads((GOLDENS / f"{tool}.json").read_text(encoding="utf-8"))


def listed(tool: str, viewer: str) -> dict[str, Any] | None:
    """What the TypeScript server's tools/list gave ``viewer`` for ``tool``."""
    entry = golden(tool)["list"][viewer]
    return entry if isinstance(entry, dict) else None  # pyright: ignore[reportUnknownVariableType]


def recorded_refusal(tool: str) -> dict[str, Any]:
    """The JSON-RPC error the TypeScript server recorded for ``tool`` called while hidden."""
    for call in golden(tool)["calls"]:
        error = call["outcome"].get("error")
        if error is not None:
            return error
    raise AssertionError(f"{tool}: the golden records no JSON-RPC error")


class GetWaterArgs(BaseModel):
    # An unknown argument is ignored, as zod's ``z.object`` does on the TypeScript
    # server: no ``extra="forbid"`` (core refuses a model that sets it).
    model_config = ConfigDict(populate_by_name=True)

    date: str | None = None
    from_: str | None = Field(default=None, alias="from")
    to: str | None = None
    user_id: str | None = None


class ShareLinkArgs(BaseModel):
    kind: str
    target_id: str | None = None
    expires_in_days: float | None = None


class FridgeLocationArgs(BaseModel):
    name: str = Field(min_length=1)


class SummaryArgs(BaseModel):
    model_config = ConfigDict(extra="allow")


class LogMealArgs(BaseModel):
    model_config = ConfigDict(extra="allow")


async def get_water(args: GetWaterArgs) -> dict[str, Any]:
    return {"water_ml": 0, "date": args.date}


async def create_share_link(args: ShareLinkArgs) -> dict[str, Any]:
    if args.kind == "recipe" and args.target_id is None:
        # The words the TypeScript server recorded for this refusal (create_share_link#2).
        raise ApiError(Code.invalid_input, "A recipe link needs a recipe.")
    return {"id": "link-1", "kind": args.kind}


async def add_fridge_location(args: FridgeLocationArgs) -> dict[str, Any]:
    return {"id": "location-1", "name": args.name}


async def get_nutrition_summary(args: SummaryArgs) -> str:
    return "summary"


async def log_meal(args: LogMealArgs) -> str:
    return "logged"


def sample_tool(
    name: str,
    domain: str,
    arguments: type[BaseModel],
    handler: Any,
    *,
    gate: str | None = None,
    widget_needs_goals: bool = False,
) -> RecordedTool:
    schemas = load_tool_schemas(GOLDENS / "domains" / domain / "tool_schemas.json")[
        name
    ]
    # Tools whose _meta carries a widget have it recorded for the owner, not the member.
    owner = listed(name, "owner") or {}
    member = listed(name, "member") or owner
    return RecordedTool.create(
        name=name,
        title=owner["title"],
        description=owner["description"],
        annotations=owner.get("annotations"),
        recorded=schemas,
        arguments=arguments,
        handler=handler,
        gate=gate,
        widget_needs_goals=widget_needs_goals,
        meta=member.get("_meta"),
        widget_meta=(
            {k: v for k, v in owner["_meta"].items()}
            if "_meta" in owner and "_meta" not in member
            else None
        ),
    )


def register(mcp: FastMCP) -> None:
    mcp.add_tool(sample_tool("get_water", "water", GetWaterArgs, get_water))
    mcp.add_tool(
        sample_tool(
            "add_fridge_location", "kitchen", FridgeLocationArgs, add_fridge_location
        )
    )
    mcp.add_tool(
        sample_tool(
            "create_share_link",
            "recipes",
            ShareLinkArgs,
            create_share_link,
            gate="mcp-share-links",
        )
    )
    mcp.add_tool(
        sample_tool(
            "get_nutrition_summary", "nutrition", SummaryArgs, get_nutrition_summary
        )
    )
    # Q71: log_meal, log_recipe_portion and update_meal show their widget only to a
    # person who has widgets on and has set goals.
    mcp.add_tool(
        sample_tool(
            "log_meal", "nutrition", LogMealArgs, log_meal, widget_needs_goals=True
        )
    )


SAMPLE_DOMAIN = Domain(name="sample", register_tools=register)


def one_tool_domain(
    name: str, domain: str, arguments: type[BaseModel], handler: Any
) -> Domain:
    """A domain whose only tool is ``name``, with the recorded schemas of ``domain``."""

    def register_one(mcp: FastMCP) -> None:
        mcp.add_tool(sample_tool(name, domain, arguments, handler))

    return Domain(name=f"sample_{name}", register_tools=register_one)


def get_water_domain(handler: Any) -> Domain:
    """A domain whose only tool is ``get_water`` with ``handler`` behind it."""
    return one_tool_domain("get_water", "water", GetWaterArgs, handler)
