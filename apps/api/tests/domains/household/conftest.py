"""The real-schema fixtures of the core tests, for the household domain, and a way to
call its tools as a given bearer."""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any, cast

from fastmcp import FastMCP

from foodable_api.core import mcp as core_mcp
from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.mcp import McpViewer, RecordedTool, SentAsRecorded
from foodable_api.domains.household import tools
from tests.core.conftest import (
    fresh_flag_cache,
    migrated_core_template,
    real_db,
    real_db_name,
)

__all__ = [
    "call_tool",
    "fresh_flag_cache",
    "migrated_core_template",
    "real_db",
    "real_db_name",
]


@contextmanager
def _as(actor: UserActor | HouseholdActor) -> Generator[None]:
    kind = "household" if isinstance(actor, HouseholdActor) else "user"
    # The caller a served /mcp call carries (``ViewerToolsMiddleware.on_call_tool``).
    call_viewer = core_mcp._call_viewer  # pyright: ignore[reportPrivateUsage]
    viewer_kind = core_mcp._viewer_kind  # pyright: ignore[reportPrivateUsage]
    viewer_token = call_viewer.set(McpViewer(kind=kind, actor=actor))
    kind_token = viewer_kind.set(kind)
    try:
        yield
    finally:
        viewer_kind.reset(kind_token)
        call_viewer.reset(viewer_token)


async def call_tool(
    actor: UserActor | HouseholdActor, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """The tool's ``tools/call`` result, as the bearer ``actor`` calls it."""
    mcp = FastMCP("household")
    tools.register(mcp)
    found = await mcp.get_tool(name)
    assert isinstance(found, RecordedTool)
    with _as(actor):
        answered = await found.run(arguments)
    return (
        cast("SentAsRecorded", answered)
        .to_mcp_result()
        .model_dump(mode="json", by_alias=True, exclude_none=True)
    )
