"""core/mcp.py: recorded tool schemas, per-viewer lists, hidden tools.

The mechanism is proven on three sample tools built from what the TypeScript server
recorded (tests/support/sample_tools.py): ``get_water`` (its input schema differs by
token kind), ``create_share_link`` (behind the ``mcp-share-links`` flag) and
``get_nutrition_summary`` (``_meta.ui`` only for a person with widgets on).
"""

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp.tools.base import ToolResult
from mcp_types import TextContent
from pydantic import BaseModel, ConfigDict
from starlette.requests import Request

from foodable_api.core import mcp as core_mcp
from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.auth.bearer import bearer_viewer
from foodable_api.core.errors import ApiError, Code, problem_body, validation_text
from foodable_api.core.guard import ToolCaller
from foodable_api.core.mcp import (
    McpViewer,
    RecordedTool,
    ViewerResolver,
    current_caller,
    load_tool_schemas,
)
from foodable_api.main import create_app
from tests.support.app import make_settings, serving
from tests.support.mcp import ERAS, parse_body, result, rpc, schema_text
from tests.support.parity import recorded_call, recorded_tool_errors, validation_shape
from tests.support.sample_tools import (
    GOLDENS,
    SAMPLE_DOMAIN,
    GetWaterArgs,
    get_water_domain,
    listed,
    one_tool_domain,
    recorded_refusal,
)

PACKAGE = Path(__file__).parent.parent.parent / "foodable_api"


async def header_viewer(request: Request) -> McpViewer:
    """Test resolver: the viewer a request names in headers (not the bearer resolver)."""
    h = request.headers
    flags = frozenset(f for f in h.get("x-test-flags", "").split(",") if f)
    return McpViewer(
        kind="household" if h.get("x-test-kind") == "household" else "user",
        flags=flags,
        widgets=h.get("x-test-widgets") == "on",
        goals=h.get("x-test-goals") == "on",
    )


def sample_app(resolver: ViewerResolver | None = header_viewer):
    return create_app(
        make_settings(), domains=[SAMPLE_DOMAIN], viewer_resolver=resolver
    )


def as_viewer(
    kind: str = "user", flags: str = "", widgets: bool = False, goals: bool = False
) -> dict[str, str]:
    return {
        "x-test-kind": kind,
        "x-test-flags": flags,
        "x-test-widgets": "on" if widgets else "off",
        "x-test-goals": "on" if goals else "off",
    }


async def tools_for(
    client: httpx.AsyncClient, era: str, **viewer: Any
) -> dict[str, dict[str, Any]]:
    listing = await result(client, "tools/list", era=era, headers=as_viewer(**viewer))
    return {tool["name"]: tool for tool in listing["tools"]}


# ---- the recorded schema, byte for byte, for both token kinds ----


@pytest.mark.parametrize("era", ERAS)
async def test_a_tool_advertises_its_recorded_schema_byte_for_byte_for_both_kinds(
    era: str,
) -> None:
    async with serving(sample_app()) as client:
        for kind, viewer in (("household", "household"), ("user", "owner")):
            tools = await tools_for(client, era, kind=kind, flags="mcp-share-links")
            recorded = listed("get_water", viewer)
            assert recorded is not None
            live = tools["get_water"]
            # Same bytes below the two levels the SDK writes itself (schema_text),
            # and the same value for the whole entry.
            assert schema_text(live) == schema_text(recorded)
            assert live == recorded


async def test_the_two_token_kinds_really_differ_so_the_choice_is_tested() -> None:
    household = listed("get_water", "household")
    user = listed("get_water", "owner")
    assert household is not None
    assert user is not None
    assert household["inputSchema"]["required"] == ["user_id"]
    assert "required" not in user["inputSchema"]
    async with serving(sample_app()) as client:
        as_household = await tools_for(client, ERAS[0], kind="household")
        as_user = await tools_for(client, ERAS[0], kind="user")
    assert (
        as_household["get_water"]["inputSchema"] != as_user["get_water"]["inputSchema"]
    )


@pytest.mark.parametrize("era", ERAS)
async def test_an_output_schema_is_advertised_as_recorded(era: str) -> None:
    async with serving(sample_app()) as client:
        tools = await tools_for(
            client, era, kind="user", flags="mcp-share-links", widgets=True
        )
    recorded = listed("create_share_link", "owner")
    assert recorded is not None
    assert schema_text(tools["create_share_link"]) == schema_text(recorded)
    assert tools["create_share_link"]["outputSchema"] == recorded["outputSchema"]


async def test_no_fastmcp_key_reaches_the_wire_in_any_meta() -> None:
    async with serving(sample_app()) as client:
        for era in ERAS:
            for kind in ("household", "user"):
                tools = await tools_for(
                    client, era, kind=kind, flags="mcp-share-links", widgets=True
                )
                for tool in tools.values():
                    assert "fastmcp" not in (tool.get("_meta") or {}), tool["name"]
                    assert "fastmcp" not in json.dumps(tool)


# ---- a flag-gated tool is hidden from one viewer and shown to another ----


@pytest.mark.parametrize("era", ERAS)
async def test_a_gated_tool_is_listed_only_for_a_viewer_with_the_flag_on(
    era: str,
) -> None:
    async with serving(sample_app()) as client:
        without = await tools_for(client, era)
        with_flag = await tools_for(client, era, flags="mcp-share-links")
    assert "create_share_link" not in without
    assert "create_share_link" in with_flag
    assert set(with_flag) - set(without) == {"create_share_link"}
    # The ungated tools are the same for both.
    assert {k: v for k, v in with_flag.items() if k != "create_share_link"} == without


async def test_a_hidden_tool_is_refused_with_the_error_the_typescript_server_recorded() -> (
    None
):
    # The TS recording: create_share_link called with its flag off is a JSON-RPC error
    # (-32602, "Tool create_share_link not found"), not a tools/call result.
    recorded = recorded_refusal("create_share_link")
    assert recorded["code"] == -32602
    args = {"kind": "grocery_list"}
    async with serving(sample_app()) as client:
        for era in ERAS:
            res = await rpc(
                client,
                "tools/call",
                {"name": "create_share_link", "arguments": args},
                era=era,
                headers=as_viewer(),
            )
            body = parse_body(res)
            assert "result" not in body, (era, body)
            error = body["error"]
            assert error["code"] == recorded["code"], era
            assert error["message"] == recorded["message"], era
            assert error.get("data") == recorded["data"], era


async def test_an_unknown_tool_is_refused_the_same_way_with_its_own_name() -> None:
    recorded = recorded_refusal("create_share_link")
    async with serving(sample_app()) as client:
        for era in ERAS:
            res = await rpc(
                client,
                "tools/call",
                {"name": "no_such_tool", "arguments": {}},
                era=era,
                headers=as_viewer(),
            )
            error = parse_body(res)["error"]
            assert error["code"] == recorded["code"], era
            assert error["message"] == "Tool no_such_tool not found", era
            assert error["message"] == recorded["message"].replace(
                "create_share_link", "no_such_tool"
            )


async def test_a_gated_tool_is_not_refused_for_a_viewer_with_the_flag() -> None:
    async with serving(sample_app()) as client:
        for era in ERAS:
            res = await rpc(
                client,
                "tools/call",
                {"name": "create_share_link", "arguments": {"kind": "grocery_list"}},
                era=era,
                headers=as_viewer(flags="mcp-share-links"),
            )
            assert "error" not in parse_body(res), era


async def test_a_visible_gated_tool_can_be_called() -> None:
    async with serving(sample_app()) as client:
        for era in ERAS:
            called = await result(
                client,
                "tools/call",
                {"name": "create_share_link", "arguments": {"kind": "grocery_list"}},
                era=era,
                headers=as_viewer(flags="mcp-share-links"),
            )
            assert not called.get("isError")
            assert called["structuredContent"] == {
                "id": "link-1",
                "kind": "grocery_list",
            }


async def test_the_decision_is_per_request_not_per_server() -> None:
    async with serving(sample_app()) as client:
        a = await tools_for(client, ERAS[0], flags="mcp-share-links")
        b = await tools_for(client, ERAS[0])
        c = await tools_for(client, ERAS[0], flags="mcp-share-links")
    assert "create_share_link" in a
    assert "create_share_link" not in b
    assert "create_share_link" in c


# ---- _meta.ui only for a person with widgets on ----


async def test_widget_meta_is_set_for_a_viewer_with_widgets_on_and_absent_otherwise() -> (
    None
):
    owner = listed("get_nutrition_summary", "owner")
    member = listed("get_nutrition_summary", "member")
    assert owner is not None
    assert member is not None
    assert "_meta" in owner
    assert "_meta" not in member
    async with serving(sample_app()) as client:
        for era in ERAS:
            on = await tools_for(client, era, widgets=True)
            off = await tools_for(client, era, widgets=False)
            assert on["get_nutrition_summary"] == owner
            assert off["get_nutrition_summary"] == member
            assert "_meta" not in off["get_nutrition_summary"]


async def test_a_goals_tool_shows_its_widget_only_with_widgets_on_and_goals_set() -> (
    None
):
    # Today's factory also asks whether the person has goals for log_meal,
    # log_recipe_portion and update_meal; get_nutrition_summary only asks for widgets.
    recorded_with = listed("log_meal", "owner")
    recorded_without = listed("log_meal", "member")
    assert recorded_with is not None
    assert recorded_without is not None
    assert recorded_with["_meta"]["ui"]["resourceUri"]
    assert "_meta" not in recorded_without
    async with serving(sample_app()) as client:
        for era in ERAS:
            both = await tools_for(client, era, widgets=True, goals=True)
            no_goals = await tools_for(client, era, widgets=True, goals=False)
            no_widgets = await tools_for(client, era, widgets=False, goals=True)
            neither = await tools_for(client, era, widgets=False, goals=False)
            assert both["log_meal"] == recorded_with, era
            for view in (no_goals, no_widgets, neither):
                assert view["log_meal"] == recorded_without, era
            # A tool whose widget does not depend on goals is unaffected by them.
            assert "_meta" in no_goals["get_nutrition_summary"], era
            assert "_meta" not in no_widgets["get_nutrition_summary"], era


# ---- tool errors read as the TypeScript server's did ----
#
# Three forms, each replayed against what the TS server recorded (tests/parity/goldens):
#   an argument refusal   Input validation error: Invalid arguments for tool <name>: ...
#   a thrown domain error Error: <message>
#   anything unexpected   Error: <message>, never FastMCP's "Error calling tool ..."
# A text-only error has no structuredContent: 207 of the 212 recorded errors have none.


async def call_tool(
    client: httpx.AsyncClient,
    era: str,
    name: str,
    arguments: dict[str, Any],
    **viewer: Any,
) -> dict[str, Any]:
    return await result(
        client,
        "tools/call",
        {"name": name, "arguments": arguments},
        era=era,
        headers=as_viewer(**viewer),
    )


def recorded_text(tool: str, call_id: str) -> str:
    outcome: Any = recorded_call(tool, call_id)["outcome"]
    return outcome["result"]["content"][0]["text"]


@pytest.mark.parametrize("era", ERAS)
async def test_an_argument_refusal_reads_as_the_typescript_server_recorded_it(
    era: str,
) -> None:
    recorded = recorded_text("add_fridge_location", "add_fridge_location#2")
    async with serving(sample_app()) as client:
        called = await call_tool(client, era, "add_fridge_location", {"name": ""})
    assert called["isError"] is True
    assert "structuredContent" not in called
    live = called["content"][0]["text"]
    # The prefix, the tool name and the argument path are the recording's; the message
    # after the path is pydantic's, and the parity check does not compare it.
    assert live.startswith(
        "Input validation error: Invalid arguments for tool add_fridge_location: name: "
    )
    assert recorded.startswith(live.split("name: ")[0] + "name: ")
    assert validation_shape(live) == validation_shape(recorded)
    assert live != recorded


@pytest.mark.parametrize("era", ERAS)
async def test_an_unknown_argument_is_ignored_as_the_typescript_server_does(
    era: str,
) -> None:
    # zod's z.object strips what it does not know, and none of the 107 recorded input
    # schemas has additionalProperties: false: an agent that sends an extra argument gets
    # an answer today, and the handler never sees it.
    seen: list[dict[str, Any]] = []

    async def capture(args: GetWaterArgs) -> dict[str, Any]:
        seen.append(args.model_dump())
        return {"water_ml": 0, "date": args.date}

    app = create_app(
        make_settings(),
        domains=[get_water_domain(capture)],
        viewer_resolver=header_viewer,
    )
    async with serving(app) as client:
        called = await call_tool(client, era, "get_water", {"nope": 1, "date": "d"})
    assert not called.get("isError"), called
    assert called["structuredContent"] == {"water_ml": 0, "date": "d"}
    assert seen == [{"date": "d", "from_": None, "to": None, "user_id": None}]


class ForbiddingArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


async def never_called(_: ForbiddingArgs) -> None:
    raise AssertionError("never called")


def test_a_model_that_forbids_extra_arguments_cannot_be_registered() -> None:
    # The sample once opted into extra="forbid" and a core test called that the rule.
    # Core refuses it where a tool is built, so a port that copies a sample cannot bring
    # the refusal back.
    schemas = load_tool_schemas(GOLDENS / "domains" / "water" / "tool_schemas.json")
    with pytest.raises(ValueError, match="extra"):
        RecordedTool.create(
            name="get_water",
            title="t",
            description="d",
            annotations=None,
            recorded=schemas["get_water"],
            arguments=ForbiddingArgs,
            handler=never_called,
        )


class LogWaterArgs(BaseModel):
    amount_ml: int
    logged_at: str | None = None


async def log_water(args: LogWaterArgs) -> dict[str, Any]:
    return {"amount_ml": args.amount_ml}


@pytest.mark.parametrize("era", ERAS)
async def test_argument_types_are_pydantics_lax_rules_which_take_all_zod_takes(
    era: str,
) -> None:
    # The rule core picked (mcp.py): pydantic's default lax mode, not strict=True.
    # zod accepts a JSON number that is whole, and a client that computes 0.25 * 1000
    # sends 250.0, which strict mode refuses for an int. Lax accepts everything zod does
    # and a few things zod refuses (a numeric string), so no call that works today fails.
    app = create_app(
        make_settings(),
        domains=[one_tool_domain("log_water", "water", LogWaterArgs, log_water)],
        viewer_resolver=header_viewer,
    )
    async with serving(app) as client:
        for sent, accepted in ((250, 250), (250.0, 250), ("250", 250)):
            called = await call_tool(client, era, "log_water", {"amount_ml": sent})
            assert not called.get("isError"), (sent, called)
            assert called["structuredContent"] == {"amount_ml": accepted}, sent
        refused = await call_tool(client, era, "log_water", {"amount_ml": 250.5})
    assert refused["isError"] is True
    assert validation_shape(refused["content"][0]["text"]) == (
        "log_water",
        ("amount_ml",),
    )


# ---- the household token's required arguments, per token kind ----

HOUSEHOLD_REFUSALS = (
    ("get_current_time", "get_current_time#2"),
    ("export_all_data", "export_all_data#2"),
    ("get_meals", "get_meals#7"),
    ("get_profile", "get_profile#3"),
    ("start_meal_import", "start_meal_import#2"),
)


def household_refusal_for(tool: str) -> str:
    """The recorded household refusal of a missing ``user_id``, worded for ``tool``."""
    sentences = {
        recorded_text(t, call_id).replace(f"tool {t}:", "tool <tool>:")
        for t, call_id in HOUSEHOLD_REFUSALS
    }
    # Five tools, one sentence once the tool's name is taken out.
    assert len(sentences) == 1, sentences
    return sentences.pop().replace("<tool>", tool)


@pytest.mark.parametrize("era", ERAS)
async def test_a_household_call_without_user_id_is_refused_as_the_typescript_server_recorded(
    era: str,
) -> None:
    # 30 tools require user_id in the household token's schema only; the TS server recorded
    # six refusals of exactly that, one per tool. The viewer's kind reaches run().
    async with serving(sample_app()) as client:
        called = await call_tool(client, era, "get_water", {}, kind="household")
    assert called["isError"] is True
    assert "structuredContent" not in called
    assert called["content"] == [
        {"type": "text", "text": household_refusal_for("get_water")}
    ]
    assert called["content"][0]["text"] == (
        "Input validation error: Invalid arguments for tool get_water: "
        "user_id: Invalid input: expected string, received undefined"
    )


@pytest.mark.parametrize("era", ERAS)
async def test_the_same_call_without_user_id_works_for_a_person_and_with_it_for_the_household(
    era: str,
) -> None:
    async with serving(sample_app()) as client:
        person = await call_tool(client, era, "get_water", {}, kind="user")
        household = await call_tool(
            client, era, "get_water", {"user_id": "u-1"}, kind="household"
        )
    assert not person.get("isError"), person
    assert not household.get("isError"), household


@pytest.mark.parametrize("era", ERAS)
async def test_a_null_user_id_is_refused_for_the_household_as_zod_refuses_null(
    era: str,
) -> None:
    async with serving(sample_app()) as client:
        household = await call_tool(
            client, era, "get_water", {"user_id": None}, kind="household"
        )
        person = await call_tool(
            client, era, "get_water", {"user_id": None}, kind="user"
        )
    assert household["content"] == [
        {
            "type": "text",
            "text": "Input validation error: Invalid arguments for tool get_water: "
            "user_id: Invalid input: expected string, received null",
        }
    ]
    assert household["isError"] is True
    # The person's schema does not require it, so a null there is the model's business.
    assert not person.get("isError"), person


@pytest.mark.parametrize("era", ERAS)
async def test_issues_come_in_the_recorded_schemas_argument_order(era: str) -> None:
    # zod reports in the schema's key order: date comes before user_id.
    async with serving(sample_app()) as client:
        called = await call_tool(
            client, era, "get_water", {"date": 5}, kind="household"
        )
    text = called["content"][0]["text"]
    assert validation_shape(text) == ("get_water", ("date", "user_id"))


@pytest.mark.parametrize("era", ERAS)
async def test_an_argument_the_model_and_the_schema_both_require_is_reported_once(
    era: str,
) -> None:
    async with serving(sample_app()) as client:
        for kind in ("household", "user"):
            called = await call_tool(client, era, "add_fridge_location", {}, kind=kind)
            shape = validation_shape(called["content"][0]["text"])
            assert shape == ("add_fridge_location", ("name",)), kind


async def test_two_callers_of_different_kinds_at_once_are_each_judged_by_their_own() -> (
    None
):
    async with serving(sample_app()) as client:
        outcomes = await asyncio.gather(
            *(
                call_tool(client, ERAS[0], "get_water", {}, kind=kind)
                for kind in ("household", "user") * 5
            )
        )
    assert [bool(o.get("isError")) for o in outcomes] == [True, False] * 5


async def test_a_handler_reads_the_caller_of_its_own_call() -> None:
    """``current_caller`` is the resolved viewer's actor and OAuth app, per call."""
    seen: list[ToolCaller] = []

    async def handler(_: GetWaterArgs) -> str:
        seen.append(current_caller())
        return "ok"

    async def resolver(request: Request) -> McpViewer:
        who = request.headers.get("x-test-who", "")
        if who == "household":
            return McpViewer(kind="household", actor=HouseholdActor("h1"))
        return McpViewer(kind="user", actor=UserActor(who, "h1"), client="Claude")

    app = create_app(
        make_settings(), domains=[get_water_domain(handler)], viewer_resolver=resolver
    )
    async with serving(app) as client:
        for who, args in (("u1", {}), ("household", {"user_id": "u1"}), ("u2", {})):
            await result(
                client,
                "tools/call",
                {"name": "get_water", "arguments": args},
                era=ERAS[0],
                headers={"x-test-who": who},
            )
    assert seen == [
        ToolCaller(UserActor("u1", "h1"), "Claude"),
        ToolCaller(HouseholdActor("h1"), None),
        ToolCaller(UserActor("u2", "h1"), "Claude"),
    ]


async def test_a_call_with_no_caller_is_refused_as_an_unknown_bearer() -> None:
    """A viewer with no actor (no token, or one that names nobody) never reaches a
    handler that needs a caller."""

    async def handler(_: GetWaterArgs) -> str:
        current_caller()
        return "unreachable"

    app = create_app(
        make_settings(),
        domains=[get_water_domain(handler)],
        viewer_resolver=bearer_viewer,
    )
    async with serving(app) as client:
        called = await result(
            client,
            "tools/call",
            {"name": "get_water", "arguments": {}},
            era=ERAS[0],
        )
    assert called["isError"] is True
    assert called["content"][0]["text"] == "Error: Sign in required"


async def _in_tool_call_app(handler: Any) -> Any:
    app = create_app(
        make_settings(),
        domains=[get_water_domain(handler)],
        viewer_resolver=header_viewer,
    )

    async def probe() -> dict[str, bool]:
        return {"in_tool_call": core_mcp.in_tool_call()}

    app.add_api_route("/probe", probe)
    return app


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize("kind", ["user", "household"])
async def test_in_tool_call_is_true_while_a_handler_runs_for_either_token_kind_and_false_around_it(
    era: str, kind: str
) -> None:
    seen: list[bool] = []

    async def handler(args: GetWaterArgs) -> str:
        seen.append(core_mcp.in_tool_call())
        if getattr(args, "date", None) == "2026-01-01":
            raise ApiError(Code.invalid_input, "refused")
        return "ok"

    app = await _in_tool_call_app(handler)
    arguments = {"user_id": "u1"} if kind == "household" else {}
    assert core_mcp.in_tool_call() is False
    async with serving(app) as client:
        await call_tool(client, era, "get_water", arguments, kind=kind)
        assert core_mcp.in_tool_call() is False
        await call_tool(
            client, era, "get_water", {**arguments, "date": "2026-01-01"}, kind=kind
        )
        assert (await client.get("/probe")).json() == {"in_tool_call": False}
    assert seen == [True, True]
    assert core_mcp.in_tool_call() is False


async def test_in_tool_call_is_false_in_a_rest_request_served_while_a_handler_runs() -> (
    None
):
    inside = asyncio.Event()
    release = asyncio.Event()
    seen: list[bool] = []

    async def handler(_: GetWaterArgs) -> str:
        seen.append(core_mcp.in_tool_call())
        inside.set()
        await release.wait()
        return "ok"

    app = await _in_tool_call_app(handler)
    async with serving(app) as client:
        calling = asyncio.create_task(call_tool(client, ERAS[0], "get_water", {}))
        await inside.wait()
        rest = (await client.get("/probe")).json()
        release.set()
        await calling
    assert rest == {"in_tool_call": False}
    assert seen == [True]


async def test_in_tool_call_is_false_in_work_a_call_starts_that_outlives_it() -> None:
    release = asyncio.Event()
    started: list[asyncio.Task[bool]] = []
    during: list[bool] = []

    async def late() -> bool:
        await release.wait()
        return core_mcp.in_tool_call()

    async def early() -> bool:
        return core_mcp.in_tool_call()

    async def handler(_: GetWaterArgs) -> str:
        # The task copies the call's context, as every task does.
        started.append(asyncio.create_task(late()))
        during.append(await asyncio.create_task(early()))
        return "ok"

    app = await _in_tool_call_app(handler)
    async with serving(app) as client:
        await call_tool(client, ERAS[0], "get_water", {})
    release.set()
    (after_call,) = await asyncio.gather(*started)
    assert (during, after_call) == ([True], False)


@pytest.mark.parametrize("era", ERAS)
async def test_several_refused_arguments_are_listed_in_order_joined_by_a_comma(
    era: str,
) -> None:
    async with serving(sample_app()) as client:
        called = await call_tool(client, era, "get_water", {"date": 5, "to": 6})
    text = called["content"][0]["text"]
    assert text.startswith(
        "Input validation error: Invalid arguments for tool get_water: "
    )
    assert validation_shape(text) == ("get_water", ("date", "to"))
    assert ", to: " in text


def test_every_recorded_argument_refusal_has_the_form_core_writes() -> None:
    refusals = [
        (tool, call_id, str(result["content"][0]["text"]))  # pyright: ignore[reportIndexIssue, reportUnknownArgumentType]
        for tool, call_id, result in recorded_tool_errors()
        if str(result["content"][0]["text"]).startswith("Input validation error")  # pyright: ignore[reportIndexIssue, reportUnknownArgumentType]
    ]
    # The recording holds 34; fewer would mean the goldens were thinned out.
    assert len(refusals) == 34
    for tool, call_id, text in refusals:
        shape = validation_shape(text)
        assert shape is not None, call_id
        assert shape[0] == tool, call_id
        assert shape[1], call_id
        # What core writes for these paths parses back to the same shape.
        rewritten = validation_text(tool, [(path, "x") for path in shape[1]])
        assert validation_shape(rewritten) == shape, call_id


@pytest.mark.parametrize("era", ERAS)
async def test_a_thrown_domain_error_reads_error_colon_message_as_recorded(
    era: str,
) -> None:
    recorded = recorded_text("create_share_link", "create_share_link#2")
    assert recorded == "Error: A recipe link needs a recipe."
    async with serving(sample_app()) as client:
        called = await call_tool(
            client,
            era,
            "create_share_link",
            {"kind": "recipe"},
            flags="mcp-share-links",
        )
    assert called["isError"] is True
    assert called["content"] == [{"type": "text", "text": recorded}]
    assert "structuredContent" not in called


def test_the_rest_detail_of_the_same_error_has_no_error_prefix() -> None:
    error = ApiError(Code.invalid_input, "A recipe link needs a recipe.")
    assert problem_body(error)["detail"] == "A recipe link needs a recipe."


async def raise_connection_error(_: Any) -> Any:
    raise RuntimeError("connection to the database failed")


@pytest.mark.parametrize("era", ERAS)
async def test_an_unexpected_exception_reads_error_colon_message_and_is_logged(
    era: str, caplog: pytest.LogCaptureFixture
) -> None:
    app = create_app(
        make_settings(),
        domains=[get_water_domain(raise_connection_error)],
        viewer_resolver=header_viewer,
    )
    with caplog.at_level(logging.ERROR, logger="foodable.mcp"):
        async with serving(app) as client:
            called = await call_tool(client, era, "get_water", {})
    assert called["isError"] is True
    assert called["content"] == [
        {"type": "text", "text": "Error: connection to the database failed"}
    ]
    assert "structuredContent" not in called
    assert "Error calling tool" not in json.dumps(called)
    logged = [r for r in caplog.records if r.name == "foodable.mcp"]
    assert logged
    assert logged[0].exc_info is not None


@pytest.mark.parametrize("era", ERAS)
async def test_a_result_a_tool_returns_itself_is_sent_as_it_is(era: str) -> None:
    # A guard refusal or dismiss_notice's "No such notification." is returned by the
    # handler, not thrown: core adds no prefix, no code and no structuredContent of its.
    async def refuse(_: Any) -> ToolResult:
        return ToolResult(
            content=[TextContent(text="No such notification.")],
            structured_content={"dismissed": False},
            is_error=True,
        )

    app = create_app(
        make_settings(),
        domains=[get_water_domain(refuse)],
        viewer_resolver=header_viewer,
    )
    async with serving(app) as client:
        called = await call_tool(client, era, "get_water", {})
    assert called["isError"] is True
    assert called["content"] == [{"type": "text", "text": "No such notification."}]
    assert called["structuredContent"] == {"dismissed": False}


# ---- the bearer's viewer with no token reveals nothing ----


async def test_the_default_viewer_sees_no_gated_tool_and_no_widget_meta() -> None:
    # bearer_viewer as the resolver builds the app without the auth gate, so the
    # request reaches the viewer with no token.
    async with serving(sample_app(resolver=bearer_viewer)) as client:
        for era in ERAS:
            listing = await result(client, "tools/list", era=era)
            names = {t["name"] for t in listing["tools"]}
            assert names == {
                "add_fridge_location",
                "get_water",
                "get_nutrition_summary",
                "log_meal",
            }
            by_name = {t["name"]: t for t in listing["tools"]}
            assert "_meta" not in by_name["get_nutrition_summary"]
            assert "_meta" not in by_name["log_meal"]


async def test_the_mcp_route_is_the_roots_and_not_a_mount() -> None:
    app = create_app(make_settings())
    paths = [getattr(route, "path", None) for route in app.router.routes]
    assert paths.count("/mcp") == 1
    kinds = {type(route).__name__ for route in app.router.routes}
    assert "Mount" not in kinds


# ---- the FastMCP gaps (stateless 2026-07-28): never reach for what is lost ----

FORBIDDEN = re.compile(
    r"\b(?:set_state|get_state|elicit|sample)\s*\(|\bctx\.(?:set_state|get_state|elicit|sample)\b"
)


def test_nothing_uses_state_elicitation_or_sampling() -> None:
    offenders: list[str] = []
    files = sorted(PACKAGE.rglob("*.py"))
    assert len(files) > 8
    for path in files:
        if FORBIDDEN.search(path.read_text(encoding="utf-8")):
            offenders.append(path.relative_to(PACKAGE).as_posix())
    assert offenders == []


def test_the_scan_pattern_catches_the_calls_it_exists_for() -> None:
    for line in (
        "await ctx.set_state('a', 1)",
        "ctx.get_state('a')",
        "await ctx.elicit('why', str)",
        "await ctx.sample('hi')",
        "result = await elicit(ctx)",
    ):
        assert FORBIDDEN.search(line), line
    assert not FORBIDDEN.search("sampled = 1")


def test_fastmcp_is_pinned_to_one_exact_version() -> None:
    pyproject = (PACKAGE.parent / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r'"fastmcp==\d+\.\d+\.\d+"', pyproject)


async def test_the_parse_helper_reads_both_reply_shapes() -> None:
    async with serving(sample_app()) as client:
        json_reply = await rpc(client, "tools/list", era=ERAS[1])
        sse_reply = await rpc(client, "tools/list", era=ERAS[0])
    assert json_reply.headers["content-type"].startswith("application/json")
    assert sse_reply.headers["content-type"].startswith("text/event-stream")
    assert parse_body(json_reply)["result"]["tools"]
    assert parse_body(sse_reply)["result"]["tools"]


@pytest.mark.parametrize("era", ERAS)
async def test_a_success_carries_no_is_error_as_the_typescript_server_sends_it(
    era: str,
) -> None:
    """The TypeScript SDK leaves ``isError`` out of a successful result and the recording
    recorded it so; an error still says ``isError: true``."""

    async def handler(_: GetWaterArgs) -> str:
        return "fine"

    app = create_app(
        make_settings(),
        domains=[get_water_domain(handler)],
        viewer_resolver=bearer_viewer,
    )
    async with serving(app) as client:
        called = await call_tool(client, era, "get_water", {})
        refused = await call_tool(client, era, "get_water", {"date": 5})
    assert "isError" not in called, called
    assert called["content"] == [{"type": "text", "text": "fine"}]
    assert refused["isError"] is True
