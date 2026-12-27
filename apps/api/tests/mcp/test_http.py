"""POST /mcp over HTTP: both protocol eras answer, with no redirect.

These are the transport past the auth gate: the app gets ``bearer_viewer`` as its
resolver, which builds it without the gate, so a request with no token is the
anonymous viewer, as a gated one is once it gets through (``test_gate.py``)."""

import asyncio
import json
import threading
from collections.abc import AsyncGenerator
from typing import Any

import jsonschema
import pytest
from starlette.requests import Request

from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.auth.bearer import bearer_viewer
from foodable_api.core.config import Settings
from foodable_api.core.http import BODY_LIMIT_BYTES, has_bare_constant
from foodable_api.core.mcp import McpViewer
from foodable_api.domains.recipes import service as recipes
from foodable_api.main import create_app
from foodable_api.version import version
from tests.core.conftest import (
    CLIENT_ID,
    CLIENT_SECRET,
    HOUSEHOLD_ID,
    MEMBER_ID,
    OWNER_ID,
    SECRET,
    RealDb,
    served,
)
from tests.domains.kitchen.conftest import EGGS, MILK
from tests.domains.recipes.conftest import plan_day
from tests.support.app import make_settings, serving
from tests.support.bun_eval import bun_eval
from tests.support.mcp import (
    ERA_2025,
    ERA_2026,
    ERAS,
    initialize_params,
    js_json_body,
    parse_body,
    result,
    rpc,
)
from tests.support.sample_tools import GetWaterArgs, get_water_domain


async def test_post_mcp_answers_200_with_no_redirect() -> None:
    async with serving(
        create_app(make_settings(), viewer_resolver=bearer_viewer)
    ) as client:
        res = await rpc(client, "initialize", initialize_params(), era=ERA_2025)
    assert res.status_code == 200
    assert "location" not in res.headers
    assert not res.is_redirect


async def test_a_2025_11_25_client_can_initialize() -> None:
    async with serving(
        create_app(make_settings(), viewer_resolver=bearer_viewer)
    ) as client:
        init = await result(client, "initialize", initialize_params(), era=ERA_2025)
    assert init["protocolVersion"] == ERA_2025
    assert init["serverInfo"]["name"] == "Foodable"
    assert init["serverInfo"]["version"] == version()
    assert "tools" in init["capabilities"]


async def test_a_2026_07_28_client_can_discover_the_server() -> None:
    async with serving(
        create_app(make_settings(), viewer_resolver=bearer_viewer)
    ) as client:
        found = await result(client, "server/discover", era=ERA_2026)
    assert ERA_2026 in found["supportedVersions"]
    assert found["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "Foodable"
    assert "tools" in found["capabilities"]


async def test_both_eras_list_the_tools_the_registry_domains_register() -> None:
    names: dict[str, list[str]] = {}
    async with serving(
        create_app(make_settings(), viewer_resolver=bearer_viewer)
    ) as client:
        for era in ERAS:
            listed = await result(client, "tools/list", era=era)
            names[era] = sorted(t["name"] for t in listed["tools"])
    assert names[ERA_2025] == names[ERA_2026]
    assert {"get_profile", "log_water", "log_weight", "set_household_rules"} <= set(
        names[ERA_2025]
    )


async def test_the_server_is_stateless_so_no_session_id_is_issued() -> None:
    async with serving(
        create_app(make_settings(), viewer_resolver=bearer_viewer)
    ) as client:
        res = await rpc(client, "initialize", initialize_params(), era=ERA_2025)
    assert "mcp-session-id" not in res.headers


async def test_get_mcp_is_not_allowed_in_stateless_mode() -> None:
    # TS's handleMcp answer (tests/mcp/test_entry.py pins the bytes).
    async with serving(
        create_app(make_settings(), viewer_resolver=bearer_viewer)
    ) as client:
        res = await client.get("/mcp", headers={"accept": "text/event-stream"})
    assert res.status_code == 405
    assert res.headers["allow"] == "POST"
    assert res.json()["error"]["code"] == -32000


async def test_a_trailing_slash_is_not_a_second_endpoint_and_never_a_redirect() -> None:
    # Behind a TLS proxy a slash redirect would name http:// (the api sees plain HTTP
    # from Caddy), and a platform edge that upgrades it turns the POST into a GET. The
    # TypeScript app does not match /mcp/ either (Hono's strict routing).
    async with serving(
        create_app(make_settings(), viewer_resolver=bearer_viewer)
    ) as client:
        res = await client.post(
            "/mcp/",
            json={},
            headers={"host": "food.example", "x-forwarded-proto": "https"},
        )
    assert res.status_code == 404
    assert "location" not in res.headers
    assert res.headers["content-type"].startswith("application/problem+json")
    assert res.json()["code"] == "not_found"


async def test_a_malformed_body_is_a_json_rpc_error_not_a_crash() -> None:
    async with serving(
        create_app(make_settings(), viewer_resolver=bearer_viewer)
    ) as client:
        res = await client.post(
            "/mcp",
            content=b"{not json",
            headers={
                "accept": "application/json, text/event-stream",
                "content-type": "application/json",
            },
        )
    assert res.status_code == 400
    assert parse_body(res)["error"]["code"] == -32700


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
async def test_a_bare_nan_or_infinity_is_invalid_json_as_in_typescript(
    era: str, literal: str
) -> None:
    # Python's JSON parser takes these tokens, JSON.parse does not: the TS transport
    # answers this exact parse error in both eras, whatever the method.
    body = (
        '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_water",'
        f'"arguments":{{"date":{literal}}}}}}}'
    )
    async with serving(
        create_app(make_settings(), viewer_resolver=bearer_viewer)
    ) as client:
        res = await client.post(
            "/mcp",
            content=body.encode(),
            headers={
                "accept": "application/json, text/event-stream",
                "content-type": "application/json",
                "mcp-protocol-version": era,
                "mcp-method": "tools/call",
                "mcp-name": "get_water",
            },
        )
    assert res.status_code == 400
    assert res.headers["content-type"].startswith("application/json")
    assert res.text == (
        '{"jsonrpc":"2.0","error":{"code":-32700,'
        '"message":"Parse error: Invalid JSON"},"id":null}'
    )


# The TS transport checks the Content-Type, then the Accept header, and only then runs
# JSON.parse: a body with a bare constant and a bad header gets that header's answer.
_TS_406 = (
    '{"jsonrpc":"2.0","error":{"code":-32000,"message":"Not Acceptable: Client must '
    'accept both application/json and text/event-stream"},"id":null}'
)
_TS_415 = (
    '{"jsonrpc":"2.0","error":{"code":-32000,"message":"Unsupported Media Type: '
    'Content-Type must be application/json"},"id":null}'
)


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize(
    ("headers", "status", "answer"),
    [
        ({"accept": "text/plain"}, 406, _TS_406),
        ({"accept": "application/json"}, 406, _TS_406),
        ({"content-type": "text/plain"}, 415, _TS_415),
        ({"accept": "text/plain", "content-type": "text/plain"}, 415, _TS_415),
    ],
)
async def test_a_bare_constant_after_a_bad_header_gets_the_header_s_answer(
    era: str, headers: dict[str, str], status: int, answer: str
) -> None:
    body = (
        '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_water",'
        '"arguments":{"date":NaN}}}'
    )
    async with serving(
        create_app(make_settings(), viewer_resolver=bearer_viewer)
    ) as client:
        res = await client.post(
            "/mcp",
            content=body.encode(),
            headers={
                "accept": "application/json, text/event-stream",
                "content-type": "application/json",
                "mcp-protocol-version": era,
                "mcp-method": "tools/call",
                "mcp-name": "get_water",
                **headers,
            },
        )
    assert (res.status_code, res.text) == (status, answer)
    assert res.headers["content-type"].startswith("application/json")


# What each era's transport answered a 100 000-deep body before the bare-constant
# check existed (c4a7ca59).
_DEEP_ANSWERS = {
    ERA_2025: '{"jsonrpc":"2.0","id":null,"error":{"code":-32700,'
    '"message":"Parse error: recursion limit exceeded at line 1 column 294"}}',
    ERA_2026: '{"jsonrpc":"2.0","error":{"code":-32700,"message":"Parse error"},'
    '"id":null}',
}


@pytest.mark.parametrize("era", ERAS)
async def test_a_deeply_nested_body_is_the_transport_s_parse_error_not_a_crash(
    era: str,
) -> None:
    depth = 100_000
    body = (
        '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_water",'
        '"arguments":{"date":' + "[" * depth + "]" * depth + "}}}"
    )

    async def ask() -> tuple[int, str]:
        async with serving(
            create_app(make_settings(), viewer_resolver=bearer_viewer)
        ) as client:
            res = await client.post(
                "/mcp",
                content=body.encode(),
                headers={
                    "accept": "application/json, text/event-stream",
                    "content-type": "application/json",
                    "mcp-protocol-version": era,
                    "mcp-method": "tools/call",
                    "mcp-name": "get_water",
                },
            )
        return res.status_code, res.text

    # Python's json limits nesting by the C stack it has left, so the answer depends
    # on the stack: this body needs about 14 MiB. Linux may give a new thread the
    # stack of a finished one, up to four times what it asked for, so ask for 1 MiB:
    # 8 could come back as the 16 MiB of a runner's default thread, which parses it.
    answer: list[tuple[int, str]] = []
    previous = threading.stack_size(1024 * 1024)
    try:
        worker = threading.Thread(target=lambda: answer.append(asyncio.run(ask())))
        worker.start()
    finally:
        threading.stack_size(previous)
    await asyncio.to_thread(worker.join)
    assert answer == [(400, _DEEP_ANSWERS[era])]


@pytest.mark.parametrize(
    "text", ['"NaN"', '"a NaN b"', "1e400", '{"NaN":1}', '"a\\"NaN"', '"\\\\"']
)
def test_only_a_bare_constant_token_is_refused(text: str) -> None:
    assert not has_bare_constant(f'{{"a":{text}}}')
    assert has_bare_constant(f'{{"a":[{text},NaN]}}')


async def test_a_streamed_body_over_one_megabyte_is_413_on_mcp_too() -> None:
    async def chunks() -> AsyncGenerator[bytes]:
        for _ in range(BODY_LIMIT_BYTES // 1000 + 2):
            yield b" " * 1000

    async with serving(
        create_app(make_settings(), viewer_resolver=bearer_viewer)
    ) as client:
        res = await client.post(
            "/mcp",
            content=chunks(),
            headers={
                "accept": "application/json, text/event-stream",
                "content-type": "application/json",
            },
        )
    assert res.status_code == 413
    assert res.headers["content-type"] == "application/json"
    assert res.text == '{"error":"payload_too_large"}'


# The `date` a client puts in a get_water call, as raw bytes inside a JSON string:
# invalid UTF-8, CESU surrogate bytes, lone-surrogate escapes, a pair, an escaped
# backslash.
_RAW_DATES = [
    b"a\xffb",
    b"\xed\xa0\x80",
    b"\xf4\x90\x80\x80\xc0\xaf",
    b"Pea\\ud800",
    b"Pea\\udc00",
    b"\\udfff\\ud800",
    b"\\ud83c\\udf55",
    b"\\\\ud800",
    b"Mars\\ud800\xff",
]
# A raw body: one leading BOM is the TS transport's to drop.
_RAW_BODIES = [(b"", date) for date in _RAW_DATES] + [(b"\xef\xbb\xbf", b"2020")]


def _raw_call(era: str, prefix: bytes, date: bytes) -> tuple[bytes, dict[str, str]]:
    """A get_water tools/call whose body holds ``date`` byte for byte."""
    params: dict[str, Any] = {"name": "get_water", "arguments": {"date": "@DATE@"}}
    headers = {
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
        "mcp-protocol-version": era,
    }
    if era == ERA_2026:
        headers |= {"mcp-method": "tools/call", "mcp-name": "get_water"}
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": ERA_2026,
            "io.modelcontextprotocol/clientCapabilities": {},
        }
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    return prefix + js_json_body(message).replace(b"@DATE@", date), headers


@pytest.mark.parametrize("era", ERAS)
async def test_a_body_reads_and_echoes_as_the_ts_transport_reads_and_echoes_it(
    era: str,
) -> None:
    calls = [_raw_call(era, prefix, date) for prefix, date in _RAW_BODIES]
    # The TS transport: the SDK's readRequestBody (new TextDecoder()), JSON.parse.
    want = bun_eval(
        """const { readRequestBody } = await import("@modelcontextprotocol/server");
        const out = [];
        for (const hex of input) {
            const read = await readRequestBody(new Request("http://api.test/mcp", {
                method: "POST", body: Buffer.from(hex, "hex"),
            }));
            out.push(JSON.parse(read.text).params.arguments.date);
        }
        return out;""",
        [body.hex() for body, _ in calls],
    )
    seen: list[str | None] = []

    async def echo(args: GetWaterArgs) -> dict[str, Any]:
        seen.append(args.date)
        return {"water_ml": 0, "date": args.date}

    app = create_app(
        make_settings(), domains=[get_water_domain(echo)], viewer_resolver=bearer_viewer
    )
    echoed: list[Any] = []
    async with serving(app) as client:
        for body, headers in calls:
            res = await client.post("/mcp", content=body, headers=headers)
            assert res.status_code == 200, res.text
            echoed.append(parse_body(res)["result"]["structuredContent"]["date"])
    assert seen == want
    assert echoed == want


@pytest.mark.parametrize("era", ERAS)
async def test_a_repeated_content_type_is_one_ts_refuses(era: str) -> None:
    # TS's Request.headers.get joins the two headers with ", ",
    # which isJsonContentType refuses, so the bare constant gets the 415.
    body = '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"x":NaN}}'
    async with serving(
        create_app(make_settings(), viewer_resolver=bearer_viewer)
    ) as client:
        res = await client.post(
            "/mcp",
            content=body.encode(),
            headers=[
                ("accept", "application/json, text/event-stream"),
                ("content-type", "application/json"),
                ("content-type", "application/json"),
                ("mcp-protocol-version", era),
            ],
        )
    assert (res.status_code, res.text) == (415, _TS_415)


# ---- planning is pre-logging: the five plan tools are gone

REMOVED_PLAN_TOOLS = (
    "plan_recipe",
    "get_week_plan",
    "update_plan",
    "unplan_recipe",
    "add_plan_missing_to_groceries",
)
PRE_LOGGING_TOOLS = (
    "log_recipe_for_people",
    "add_missing_to_groceries",
    "get_meals",
    "delete_meal",
    "update_meal",
)


@pytest.mark.parametrize("era", ERAS)
async def test_the_plan_tools_are_not_listed_and_the_pre_logging_ones_are(
    era: str,
) -> None:
    async with serving(
        create_app(make_settings(), viewer_resolver=bearer_viewer)
    ) as client:
        listed = await result(client, "tools/list", era=era)
    names = {t["name"] for t in listed["tools"]}
    assert names.isdisjoint(REMOVED_PLAN_TOOLS)
    assert set(PRE_LOGGING_TOOLS) <= names


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize("name", REMOVED_PLAN_TOOLS)
async def test_calling_a_removed_plan_tool_is_the_unknown_tool_error(
    era: str, name: str
) -> None:
    async with serving(
        create_app(make_settings(), viewer_resolver=bearer_viewer)
    ) as client:
        gone = parse_body(
            await rpc(client, "tools/call", {"name": name, "arguments": {}}, era=era)
        )
        nothing = parse_body(
            await rpc(client, "tools/call", {"name": "nope", "arguments": {}}, era=era)
        )
        there = parse_body(
            await rpc(
                client,
                "tools/call",
                {
                    "name": "add_missing_to_groceries",
                    "arguments": {"from": "2026-01-02", "to": "2026-01-01"},
                },
                era=era,
            )
        )
    # The replacement tool is there: it answers (here, with the sign-in refusal)
    # where a removed one is an unknown tool.
    assert "error" not in there
    assert there["result"]["content"][0]["text"] == "Error: Sign in required"
    assert gone["error"]["code"] == nothing["error"]["code"]
    assert gone["error"]["message"] == f"Tool {name} not found"
    assert nothing["error"]["message"] == "Tool nope not found"


def _settings(real: RealDb) -> Settings:
    return Settings.from_env(
        {
            "DATABASE_URL": real.owner_url,
            "DATABASE_APP_URL": real.app_url,
            "SESSION_SECRET": SECRET,
            "OAUTH_CLIENT_ID": CLIENT_ID,
            "OAUTH_CLIENT_SECRET": CLIENT_SECRET,
            "APP_ENV": "test",
        }
    )


async def _omelette(real: RealDb, eggs: str, milk: str) -> str:
    """A saved omelette for two portions: 4 eggs and 100 ml of milk."""
    db = recipes.Db(UserActor(OWNER_ID, HOUSEHOLD_ID))
    made = await recipes.create_recipe(
        db,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        name="Omelette",
        yield_portions=2,
    )
    await recipes.add_ingredient_by_id(
        db, HOUSEHOLD_ID, made.id, eggs, amount=4, unit="each"
    )
    await recipes.add_ingredient_by_id(
        db, HOUSEHOLD_ID, made.id, milk, amount=100, unit="ml"
    )
    return made.id


async def _tool(client: Any, era: str, name: str, arguments: dict[str, Any]) -> Any:
    answered = parse_body(
        await rpc(client, "tools/call", {"name": name, "arguments": arguments}, era=era)
    )
    assert "error" not in answered, answered
    assert answered["result"].get("isError") is not True, answered
    return answered["result"]


@pytest.mark.parametrize("era", ERAS)
async def test_pre_logged_meals_read_back_and_their_missing_foods_go_on_the_list(
    kitchen: RealDb, era: str
) -> None:
    """The household token pre-logs the omelette for two members over three days,
    ``get_meals`` shows each of them the meals, and ``add_missing_to_groceries`` puts
    what the six meals need on the list."""
    eggs, milk = EGGS, MILK
    omelette = await _omelette(kitchen, eggs, milk)
    first, last = plan_day(1), plan_day(3)

    async def household(_: Request) -> McpViewer:
        return McpViewer(
            kind="household",
            widgets=True,
            goals=True,
            actor=HouseholdActor(HOUSEHOLD_ID),
        )

    app = create_app(_settings(kitchen), viewer_resolver=household)
    async with served(app, kitchen) as client:
        logged = await _tool(
            client,
            era,
            "log_recipe_for_people",
            {
                "recipe_id": omelette,
                "date": first,
                "through": last,
                "meal_type": "dinner",
                "member_ids": [OWNER_ID, MEMBER_ID],
                "portions": 1,
            },
        )
        assert len(logged["structuredContent"]["meal_ids"]) == 6
        for person in (OWNER_ID, MEMBER_ID):
            read = await _tool(
                client,
                era,
                "get_meals",
                {"from": first, "to": last, "user_id": person},
            )
            meals = read["content"][0]["text"]
            for day in (plan_day(1), plan_day(2), plan_day(3)):
                assert f"## {day} (1 meal)" in meals
            assert meals.count("Description: 1 portion Omelette") == 3
        added = await _tool(
            client, era, "add_missing_to_groceries", {"from": first, "to": last}
        )
    structured = added["structuredContent"]
    assert [
        (a["display_name"], a["amount"], a["unit"]) for a in structured["added"]
    ] == [
        ("Eggs", 12, "each"),
        ("Milk", 300, "ml"),
    ]
    assert kitchen.rows(
        "select display_name, source from public.grocery_lines order by display_name"
    ) == [("Eggs", "plan"), ("Milk", "plan")]


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize("user_id", [None, OWNER_ID], ids=["household token", "person"])
async def test_a_numeric_get_food_score_meets_the_tool_s_output_schema_over_http(
    kitchen: RealDb, era: str, user_id: str | None
) -> None:
    """A food with quality data answers an integer ``score`` and a ``score_label``;
    the structured content passes the output schema ``tools/list`` advertises to that
    caller, in each protocol era."""
    kitchen.execute(
        "update public.foods set nutriscore_grade = 'a', nova_group = 1, "
        "ecoscore_grade = 'b', additives_tags = '{}', "
        "off_quality_fetched_at = now() where id = %s",
        (EGGS,),
    )

    async def caller(_: Request) -> McpViewer:
        if user_id is None:
            return McpViewer(
                kind="household",
                widgets=True,
                goals=True,
                actor=HouseholdActor(HOUSEHOLD_ID),
            )
        return McpViewer(
            kind="user",
            widgets=True,
            goals=True,
            actor=UserActor(user_id, HOUSEHOLD_ID),
        )

    app = create_app(_settings(kitchen), viewer_resolver=caller)
    async with served(app, kitchen) as client:
        listed = await result(client, "tools/list", era=era)
        (tool,) = [t for t in listed["tools"] if t["name"] == "get_food"]
        answered = await _tool(client, era, "get_food", {"food_id": EGGS})
    structured = answered["structuredContent"]
    assert isinstance(structured["score"], int)
    assert structured["score"] == 96
    assert structured["score_label"] == "good"
    jsonschema.validate(structured, tool["outputSchema"])


@pytest.mark.parametrize("era", ERAS)
async def test_search_food_and_get_food_say_a_quick_log_s_numbers_are_per_serving_in_both_eras(
    kitchen: RealDb, era: str
) -> None:
    """The text and the one field ``search_food`` already has change for a quick-logged
    food; the structured answers still meet the output schemas ``tools/list`` gives."""
    burrito = "00000000-0000-4000-8000-0f00000000c1"
    kitchen.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, calories, protein_g, carbs_g, fat_g, nutrition_source, "
        "quick_logged) values (%s, %s, 'food', 'Burrito', 'burrito', 'each', 850, 30, "
        "90, 35, 'manual', true)",
        (burrito, HOUSEHOLD_ID),
    )

    async def caller(_: Request) -> McpViewer:
        return McpViewer(kind="user", actor=UserActor(OWNER_ID, HOUSEHOLD_ID))

    app = create_app(_settings(kitchen), viewer_resolver=caller)
    async with served(app, kitchen) as client:
        listed = await result(client, "tools/list", era=era)
        schemas = {
            t["name"]: t["outputSchema"] for t in listed["tools"] if "outputSchema" in t
        }
        searched = await _tool(client, era, "search_food", {"query": "burrito"})
        got = await _tool(client, era, "get_food", {"food_id": burrito})
        eggs = await _tool(client, era, "search_food", {"query": "eggs"})
    for name, answer in (("search_food", searched), ("get_food", got)):
        jsonschema.validate(answer["structuredContent"], schemas[name])
    (hit,) = searched["structuredContent"]["foods"]
    assert (hit["serving"], hit["calories"]) == ("1 serving", 850)
    assert "850 kcal per serving" in searched["content"][0]["text"]
    assert got["content"][0]["text"].splitlines()[1] == (
        "Its numbers are per serving, not per 100 g."
    )
    assert {h["serving"] for h in eggs["structuredContent"]["foods"]} == {"100 g"}


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize("user_id", [None, OWNER_ID], ids=["household token", "person"])
async def test_a_food_and_a_recipe_made_over_mcp_are_marked_and_their_answers_do_not_say_so(
    kitchen: RealDb, era: str, user_id: str | None
) -> None:
    async def caller(_: Request) -> McpViewer:
        if user_id is None:
            return McpViewer(kind="household", actor=HouseholdActor(HOUSEHOLD_ID))
        return McpViewer(kind="user", actor=UserActor(user_id, HOUSEHOLD_ID))

    app = create_app(_settings(kitchen), viewer_resolver=caller)
    who: dict[str, Any] = {} if user_id else {"user_id": OWNER_ID}
    async with served(app, kitchen) as client:
        food = await _tool(
            client,
            era,
            "upsert_food",
            {"name": "Over Mcp Saffron", "new_food": True, **who},
        )
        recipe = await _tool(
            client,
            era,
            "create_recipe",
            {"name": "Over Mcp Stew", "yield_portions": 2, **who},
        )
        # A tool that only reads makes nothing, and a tool call that ended leaves
        # nothing marked for the next write.
        await _tool(client, era, "list_recipes", who)
    assert "ai_made" not in json.dumps([food, recipe])
    assert kitchen.rows(
        "select name, ai_made from public.foods where name = 'Over Mcp Saffron'"
    ) == [("Over Mcp Saffron", True)]
    assert kitchen.rows("select name, ai_made from public.recipes") == [
        ("Over Mcp Stew", True)
    ]
    assert (
        kitchen.scalar(
            "select count(*) from public.foods where ai_made and name <> 'Over Mcp Saffron'"
        )
        == 0
    )
