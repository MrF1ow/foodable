"""``resources/list`` and the chat widgets' ``resources/read`` (P14): the sixteen
recorded resources in the recorded order, and each ``ui://`` widget the bytes
``bun run widgets:build`` wrote, as TS serves them."""

import json
from typing import Any

import pytest
from starlette.requests import Request

from foodable_api.core.actor import HouseholdActor
from foodable_api.core.mcp import McpViewer
from foodable_api.core.mcp_widgets import WIDGET_RESOURCES
from foodable_api.main import create_app
from tests.support.app import make_settings, serving
from tests.support.mcp import ERAS, parse_body, rpc
from tests.support.parity_replay import GOLDENS
from tests.support.widgets_dist import built_widgets

_RECORDED: list[dict[str, Any]] = json.loads(
    (GOLDENS / "lists" / "household.json").read_text("utf-8")
)["resources"]
_MCP_APP = "text/html;profile=mcp-app"


async def _household(_: Request) -> McpViewer:
    return McpViewer(
        kind="household", widgets=True, goals=True, actor=HouseholdActor("h1")
    )


@pytest.mark.parametrize("era", ERAS)
async def test_resources_list_is_the_recorded_one(era: str) -> None:
    app = create_app(make_settings(), viewer_resolver=_household)
    async with serving(app) as client:
        res = await rpc(client, "resources/list", era=era)
    listed = parse_body(res)["result"]["resources"]
    assert len(listed) == 16
    assert listed == _RECORDED


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize("widget", WIDGET_RESOURCES, ids=lambda w: w.file)
async def test_a_widget_reads_as_the_built_file(era: str, widget: Any) -> None:
    html = (built_widgets() / widget.file).read_text("utf-8")
    app = create_app(make_settings(), viewer_resolver=_household)
    async with serving(app) as client:
        res = await rpc(client, "resources/read", {"uri": widget.uri}, era=era)
    contents = parse_body(res)["result"]["contents"]
    assert contents == [
        {
            "uri": widget.uri,
            "mimeType": _MCP_APP,
            "text": html,
            "_meta": {"ui": {"prefersBorder": True}},
        }
    ]
