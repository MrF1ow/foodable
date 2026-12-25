"""The Python twins of TS's snapshot and size-budget tests in ``apps/server/src/
mcp.test.ts``: ``tools/list`` names the snapshot's tools in its order, with
every flag on, and the snapshot less the flag-gated sharing tools with every flag
off; the all-flags-on list stays within TS's budget. The snapshot is the api's
own since TS's copy was removed."""

import json
from typing import Any

import pytest
from starlette.requests import Request

from foodable_api.core.actor import HouseholdActor
from foodable_api.core.flags import FLAGS
from foodable_api.core.js_text import json_stringify
from foodable_api.core.mcp import McpViewer
from foodable_api.core.mcp_order import TOOL_ORDER
from foodable_api.main import create_app
from foodable_api.version import repo_root
from tests.support.app import make_settings, serving
from tests.support.mcp import ERAS, parse_body, rpc

SNAPSHOT = (
    repo_root() / "apps" / "api" / "tests" / "snapshots" / "tools-list.snapshot.json"
)
NAMES: list[str] = json.loads(SNAPSHOT.read_text("utf-8"))
# What ``mcp.test.ts`` budgets: JSON.stringify(tools).length and tools.length.
TOOLS_LIST_MAX_CHARS = 237503
TOOLS_LIST_MAX_COUNT = 104
SHARING_TOOLS = frozenset(
    {
        "create_share_link",
        "list_share_links",
        "revoke_share_link",
        "import_shared_recipe",
    }
)


def _resolver(flags: frozenset[str]):
    async def resolve(_: Request) -> McpViewer:
        return McpViewer(
            kind="household",
            flags=flags,
            widgets=True,
            goals=True,
            actor=HouseholdActor("h1"),
        )

    return resolve


async def _listed(era: str, flags: frozenset[str]) -> list[dict[str, Any]]:
    app = create_app(make_settings(), viewer_resolver=_resolver(flags))
    async with serving(app) as client:
        res = await rpc(client, "tools/list", era=era)
    assert res.status_code == 200, res.text
    return parse_body(res)["result"]["tools"]


def test_the_declared_tool_order_is_the_snapshot() -> None:
    assert list(TOOL_ORDER) == NAMES
    assert len(NAMES) == 104


@pytest.mark.parametrize("era", ERAS)
async def test_tools_list_names_and_order_match_the_snapshot(era: str) -> None:
    tools = await _listed(era, frozenset(FLAGS))
    assert [t["name"] for t in tools] == NAMES


@pytest.mark.parametrize("era", ERAS)
async def test_with_every_flag_off_the_sharing_tools_are_gone(era: str) -> None:
    tools = await _listed(era, frozenset())
    assert [t["name"] for t in tools] == [n for n in NAMES if n not in SHARING_TOOLS]
    assert len(tools) == 100


def _js_length(text: str) -> int:
    """``String.length``: UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


@pytest.mark.parametrize("era", ERAS)
async def test_all_flags_on_tools_list_stays_within_the_size_budget(era: str) -> None:
    tools = await _listed(era, frozenset(FLAGS))
    assert len(tools) <= TOOLS_LIST_MAX_COUNT
    assert _js_length(json_stringify(tools)) <= TOOLS_LIST_MAX_CHARS


@pytest.mark.parametrize("era", ERAS)
async def test_log_meal_items_text_names_the_quick_log_and_the_list_still_fits(
    era: str,
) -> None:
    """``items`` says totals with items are ignored (or refused where macros are
    required) and totals alone log one serving of a food of that name (made if new,
    never changed when it exists), which holds with ``strict-macros`` on or off, and
    the list stays within budget with that text."""
    tools = await _listed(era, frozenset(FLAGS))
    (log_meal,) = [t for t in tools if t["name"] == "log_meal"]
    said = log_meal["inputSchema"]["properties"]["items"]["description"]
    assert "totals sent with items are ignored with a warning, or refused if" in said
    assert "omit items and send calories, protein_g, carbs_g and fat_g" in said
    assert "one serving of a food of that name is logged, made if new" in said
    assert "With fewer it logs only the totals, or is refused if macros are" in said
    assert "reusable" not in said
    assert "logs a note" not in said
    assert _js_length(json_stringify(tools)) <= TOOLS_LIST_MAX_CHARS


@pytest.mark.parametrize("era", ERAS)
async def test_update_meal_says_its_nutrition_fields_may_be_refused_and_the_list_fits(
    era: str,
) -> None:
    """``update_meal``'s text is fixed at boot, so it says the nutrition fields may
    be refused and what to do instead, true with ``strict-macros`` on or off, and the
    advice to backfill holds only where they are accepted. Still no tool added."""
    tools = await _listed(era, frozenset(FLAGS))
    (update_meal,) = [t for t in tools if t["name"] == "update_meal"]
    said = update_meal["description"]
    assert "The nutrition fields may be refused" in said
    assert "so change items instead" in said
    assert (
        "a meal with no items changes only its time, type, description and notes"
        in said
    )
    assert "Where they are accepted, this also backfills nutrition" in said
    assert "BACKFILL" not in said
    assert len(tools) == TOOLS_LIST_MAX_COUNT
    assert _js_length(json_stringify(tools)) <= TOOLS_LIST_MAX_CHARS


def test_the_budget_the_docs_state_is_the_budget_the_test_holds() -> None:
    """The note in ``docs/agents/mcp-server.md`` names the cap and the tool count
    this file holds the list to, so a change to a tool's text is measured against
    the number the page says."""
    note = (repo_root() / "docs" / "agents" / "mcp-server.md").read_text("utf-8")
    assert f"{TOOLS_LIST_MAX_CHARS:,}" in note
    assert f"{TOOLS_LIST_MAX_COUNT} tools" in note
