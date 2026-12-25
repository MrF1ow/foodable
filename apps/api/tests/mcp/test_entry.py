"""What ``/mcp`` answers before a server sees the request, pinned to TS.

Each request goes to TS's own ``handleMcp`` (``tests.support.ts_mcp``) and to the api
past its auth gate, and the two answers must agree on the status, the Content-Type and
the body, byte for byte. The served cases ask for something whose answer is the same
bytes on both servers (``ping``, an unknown tool), so they show that the request was
served, not refused.
"""

import base64
import json
from typing import Any, cast

import pytest
from starlette.requests import Request

from foodable_api import version as package_version
from foodable_api.core.actor import HouseholdActor
from foodable_api.core.mcp import McpViewer
from foodable_api.main import create_app
from tests.mcp.conftest import with_the_needs_macros_line
from tests.support.app import make_settings, serving
from tests.support.parity_ported import API_ONLY_TOOLS
from tests.support.ts_mcp import Answer, RawRequest, ts_answers

_BOTH: tuple[str, str] = ("accept", "application/json, text/event-stream")
_JSON: tuple[str, str] = ("content-type", "application/json")
_GOOD: list[tuple[str, str]] = [_BOTH, _JSON]
_META: dict[str, Any] = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}
_V25 = ("mcp-protocol-version", "2025-11-25")
_V26 = ("mcp-protocol-version", "2026-07-28")


def _body(value: Any) -> bytes:
    return json.dumps(value).encode()


def _request(
    method: str, params: dict[str, Any] | None = None, *, meta: Any = _META, id: Any = 1
) -> dict[str, Any]:
    p = dict(params or {})
    if meta is not None:
        p["_meta"] = meta
    return {"jsonrpc": "2.0", "id": id, "method": method, "params": p}


def _modern(method: str, *extra: tuple[str, str]) -> list[tuple[str, str]]:
    return [*_GOOD, _V26, ("mcp-method", method), *extra]


_PING = _request("ping", meta=None)
_CALL_NOPE = _request("tools/call", {"name": "nope", "arguments": {}})
_CALL_PROFILE = _request("tools/call", {"name": "get_profile", "arguments": {}})
_INIT = _request(
    "initialize",
    {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "c", "version": "1"},
    },
    meta=None,
)

# Cursors TS's request schema refuses: it wants a string.
_CURSORS: tuple[tuple[str, Any], ...] = (
    ("null", None),
    ("a number", 5),
    ("an object", {}),
)

CASES: dict[str, RawRequest] = {
    # handleMcp: POST only.
    "GET": RawRequest(method="GET", headers=[*_GOOD, _V25]),
    "DELETE": RawRequest(method="DELETE", headers=[*_GOOD, _V26]),
    "PUT": RawRequest(method="PUT", headers=_GOOD, body=b"{}"),
    # Content-Type, before the body is read.
    "text content type": RawRequest(
        headers=[_BOTH, ("content-type", "text/plain"), _V25], body=_body(_PING)
    ),
    "no content type": RawRequest(headers=[_BOTH, _V26], body=_body(_CALL_NOPE)),
    "two content types": RawRequest(headers=[*_GOOD, _JSON, _V25], body=_body(_PING)),
    "content type with parameters": RawRequest(
        headers=[_BOTH, ("content-type", "Application/JSON ; charset=utf-8"), _V25],
        body=_body(_PING),
    ),
    # A body that is not JSON goes to the legacy transport, in either era.
    "invalid json": RawRequest(headers=[*_GOOD, _V26], body=b"{nope"),
    "empty body": RawRequest(headers=[*_GOOD, _V25], body=b""),
    "trailing garbage": RawRequest(
        headers=_modern("tools/call", ("mcp-name", "nope")),
        body=_body(_CALL_NOPE) + b" x",
    ),
    "bare NaN": RawRequest(headers=[*_GOOD, _V25], body=b'{"a":NaN}'),
    "invalid json, bad accept": RawRequest(
        headers=[("accept", "text/plain"), _JSON, _V26], body=b"{nope"
    ),
    "invalid json, no accept": RawRequest(headers=[_JSON], body=b"{nope"),
    # The JSON-RPC shape.
    "empty batch": RawRequest(headers=[*_GOOD, _V25], body=b"[]"),
    "batch with a modern request": RawRequest(
        headers=_GOOD, body=_body([_request("tools/list")])
    ),
    "batch with an invalid element": RawRequest(headers=_GOOD, body=_body([{"x": 1}])),
    "a string": RawRequest(headers=[*_GOOD, _V25], body=b'"x"'),
    "an empty object": RawRequest(headers=[*_GOOD, _V26], body=b"{}"),
    "an id alone": RawRequest(headers=_GOOD, body=b'{"id":5}'),
    "a float id": RawRequest(
        headers=[*_GOOD, _V26],
        body=b'{"jsonrpc":"2.0","id":1.5,"method":"tools/list"}',
    ),
    "a null id": RawRequest(
        headers=_GOOD, body=b'{"jsonrpc":"2.0","id":null,"method":"ping"}'
    ),
    "an extra member": RawRequest(
        headers=_GOOD, body=b'{"jsonrpc":"2.0","id":1,"method":"ping","x":1}'
    ),
    # The envelope and the headers that must agree with it.
    "initialize with a modern header": RawRequest(
        headers=[*_GOOD, _V26], body=_body(_INIT)
    ),
    "modern header, no envelope": RawRequest(
        headers=_modern("tools/list"), body=_body(_request("tools/list", meta=None))
    ),
    "modern header, half an envelope": RawRequest(
        headers=_modern("tools/list"),
        body=_body(
            _request(
                "tools/list",
                meta={"io.modelcontextprotocol/clientCapabilities": {}},
            )
        ),
    ),
    "capabilities not an object": RawRequest(
        headers=_modern("tools/list"),
        body=_body(
            _request(
                "tools/list",
                meta={**_META, "io.modelcontextprotocol/clientCapabilities": 5},
            )
        ),
    ),
    "a bad log level": RawRequest(
        headers=_modern("tools/list"),
        body=_body(
            _request(
                "tools/list", meta={**_META, "io.modelcontextprotocol/logLevel": "loud"}
            )
        ),
    ),
    "version header disagrees": RawRequest(
        headers=[*_GOOD, ("mcp-protocol-version", "2026-07-29"), ("mcp-method", "x")],
        body=_body(_request("tools/list")),
    ),
    "method header disagrees": RawRequest(
        headers=_modern("subscriptions/listen", ("mcp-name", "get_profile")),
        body=_body(_CALL_PROFILE),
    ),
    "method header disagrees, string id": RawRequest(
        headers=_modern("x"), body=_body(_request("tools/list", id="abc"))
    ),
    "an unserved revision": RawRequest(
        headers=[
            *_GOOD,
            ("mcp-protocol-version", "2099-01-01"),
            ("mcp-method", "tools/list"),
        ],
        body=_body(
            _request(
                "tools/list",
                meta={**_META, "io.modelcontextprotocol/protocolVersion": "2099-01-01"},
            )
        ),
    ),
    "a 2025 envelope": RawRequest(
        headers=[*_GOOD, ("mcp-method", "tools/list")],
        body=_body(
            _request(
                "tools/list",
                meta={**_META, "io.modelcontextprotocol/protocolVersion": "2025-11-25"},
            )
        ),
    ),
    "no version header": RawRequest(
        headers=[*_GOOD, ("mcp-method", "tools/list")],
        body=_body(_request("tools/list")),
    ),
    "no method header": RawRequest(
        headers=[*_GOOD, _V26], body=_body(_request("tools/list"))
    ),
    "no name header": RawRequest(
        headers=_modern("tools/call"), body=_body(_CALL_PROFILE)
    ),
    "name header disagrees": RawRequest(
        headers=_modern("tools/call", ("mcp-name", "x")), body=_body(_CALL_PROFILE)
    ),
    "a bad base64 name": RawRequest(
        headers=_modern("tools/call", ("mcp-name", "=?base64?!!?=")),
        body=_body(_CALL_PROFILE),
    ),
    "subscriptions/listen": RawRequest(
        headers=_modern("subscriptions/listen"),
        body=_body(
            _request("subscriptions/listen", {"notifications": {"tools": True}}, id=7)
        ),
    ),
    # Accept: the legacy transport checks it, the modern path does not.
    "legacy, accept json only": RawRequest(
        headers=[("accept", "application/json"), _JSON, _V25], body=_body(_PING)
    ),
    "legacy, no accept": RawRequest(headers=[_JSON], body=_body(_PING)),
    "modern, accept text": RawRequest(
        headers=[
            ("accept", "text/plain"),
            _JSON,
            _V26,
            ("mcp-method", "tools/call"),
            ("mcp-name", "nope"),
        ],
        body=_body(_CALL_NOPE),
    ),
    "modern, no accept": RawRequest(
        headers=[_JSON, _V26, ("mcp-method", "tools/call"), ("mcp-name", "nope")],
        body=_body(_CALL_NOPE),
    ),
    # Served: whitespace round a header, a base64 name, an in-band error's status.
    "whitespace round the headers": RawRequest(
        headers=[
            *_GOOD,
            ("mcp-protocol-version", " 2026-07-28 "),
            ("mcp-method", "\ttools/call "),
            ("mcp-name", " nope "),
        ],
        body=_body(_CALL_NOPE),
    ),
    "a base64 name": RawRequest(
        headers=_modern(
            "tools/call",
            ("mcp-name", "=?base64?" + base64.b64encode(b"nope").decode() + "?="),
        ),
        body=_body(_CALL_NOPE),
    ),
    "an unknown tool, modern": RawRequest(
        headers=_modern("tools/call", ("mcp-name", "nope")), body=_body(_CALL_NOPE)
    ),
    "a ping, legacy": RawRequest(headers=[*_GOOD, _V25], body=_body(_PING)),
    # What the server serves: TS serves no prompts, logging or completions.
    "prompts/list, legacy": RawRequest(
        headers=[*_GOOD, _V25], body=_body(_request("prompts/list", meta=None))
    ),
    "prompts/list, modern": RawRequest(
        headers=_modern("prompts/list"), body=_body(_request("prompts/list"))
    ),
    "logging/setLevel, legacy": RawRequest(
        headers=[*_GOOD, _V25],
        body=_body(_request("logging/setLevel", {"level": "info"}, meta=None)),
    ),
    "completion/complete, modern": RawRequest(
        headers=_modern("completion/complete"),
        body=_body(
            _request(
                "completion/complete",
                {
                    "ref": {"type": "ref/prompt", "name": "x"},
                    "argument": {"name": "a", "value": "b"},
                },
            )
        ),
    ),
    "an unknown method, legacy": RawRequest(
        headers=[*_GOOD, _V25], body=_body(_request("nosuch/method", meta=None))
    ),
    "an unknown method, modern": RawRequest(
        headers=_modern("nosuch/method"), body=_body(_request("nosuch/method"))
    ),
    "resources/templates/list, modern": RawRequest(
        headers=[*_modern("resources/templates/list"), ("host", "parity.local")],
        body=_body(_request("resources/templates/list")),
    ),
    "no such resource, legacy": RawRequest(
        headers=[*_GOOD, _V25],
        body=_body(_request("resources/read", {"uri": "nope://x"}, meta=None)),
    ),
    # tools/call's own params: TS's request schema wants arguments to be a record.
    "arguments null, legacy": RawRequest(
        headers=[*_GOOD, _V25],
        body=_body(
            _request(
                "tools/call", {"name": "get_profile", "arguments": None}, meta=None
            )
        ),
    ),
    "arguments null, modern": RawRequest(
        headers=_modern("tools/call", ("mcp-name", "get_current_time")),
        body=_body(
            _request("tools/call", {"name": "get_current_time", "arguments": None})
        ),
    ),
    "arguments a list, legacy": RawRequest(
        headers=[*_GOOD, _V25],
        body=_body(
            _request(
                "tools/call", {"name": "get_current_time", "arguments": []}, meta=None
            )
        ),
    ),
    "no arguments, legacy": RawRequest(
        headers=[*_GOOD, _V25],
        body=_body(_request("tools/call", {"name": "nope"}, meta=None)),
    ),
    # A legacy request naming a revision the legacy transport does not know.
    "legacy, an unknown version header": RawRequest(
        headers=[*_GOOD, ("mcp-protocol-version", "1999-01-01")], body=_body(_PING)
    ),
    "legacy, a garbage version header": RawRequest(
        headers=[*_GOOD, ("mcp-protocol-version", "v1")],
        body=_body(_request("tools/list", meta=None, id="s")),
    ),
    "legacy, an older version header": RawRequest(
        headers=[*_GOOD, ("mcp-protocol-version", "2025-06-18")], body=_body(_PING)
    ),
    "legacy notification, an unknown version header": RawRequest(
        headers=[*_GOOD, ("mcp-protocol-version", "1999-01-01")],
        body=_body({"jsonrpc": "2.0", "method": "notifications/initialized"}),
    ),
    "legacy initialize, an unknown version header": RawRequest(
        headers=[
            *_GOOD,
            ("mcp-protocol-version", "1999-01-01"),
            ("host", "parity.local"),
        ],
        body=_body(_INIT),
    ),
    "no such resource, modern": RawRequest(
        headers=_modern("resources/read", ("mcp-name", "nope://x")),
        body=_body(_request("resources/read", {"uri": "nope://x"})),
    ),
    # A list's cursor: TS's request schema wants a string when it is sent.
    **{
        f"{method} cursor {label}, {era}": RawRequest(
            headers=(
                [*_GOOD, _V25, ("host", "parity.local")]
                if era == "legacy"
                else [*_modern(method), ("host", "parity.local")]
            ),
            body=_body(
                _request(
                    method,
                    {"cursor": cursor},
                    meta=None if era == "legacy" else _META,
                )
            ),
        )
        for method in ("tools/list", "resources/list", "resources/templates/list")
        for label, cursor in _CURSORS
        for era in ("legacy", "modern")
    },
    # Every legacy revision TS serves, the pre-release 2024-10-07 included.
    **{
        f"legacy {version}, {name}": RawRequest(
            headers=[
                *_GOOD,
                ("mcp-protocol-version", version),
                ("host", "parity.local"),
            ],
            body=_body(
                {
                    "ping": _PING,
                    "tools/list": _request("tools/list", meta=None),
                    "resources/list": _request("resources/list", meta=None),
                    "a notification": {
                        "jsonrpc": "2.0",
                        "method": "notifications/initialized",
                    },
                    "initialize": {
                        **_INIT,
                        "params": {**_INIT["params"], "protocolVersion": version},
                    },
                }[name]
            ),
        )
        for version in (
            "2025-11-25",
            "2025-06-18",
            "2025-03-26",
            "2024-11-05",
            "2024-10-07",
        )
        for name in (
            "ping",
            "tools/list",
            "resources/list",
            "a notification",
            "initialize",
        )
    },
}


async def _household(_: Request) -> McpViewer:
    return McpViewer(
        kind="household", widgets=True, goals=True, actor=HouseholdActor("h1")
    )


@pytest.fixture(scope="module")
def ts() -> dict[str, Answer]:
    names = list(CASES)
    return dict(zip(names, ts_answers([CASES[name] for name in names]), strict=True))


def _media(content_type: str | None) -> str:
    return (content_type or "").replace(" ", "")


_SERVER_INFO_KEYS = ("serverInfo", "io.modelcontextprotocol/serverInfo")


def _with_the_needs_macros_line(node: Any) -> Any:
    """A recorded answer whose instructions carry the line the api added."""
    if isinstance(node, list):
        return [_with_the_needs_macros_line(item) for item in cast(list[Any], node)]
    if not isinstance(node, dict):
        return node
    out = {
        key: _with_the_needs_macros_line(value)
        for key, value in cast(dict[str, Any], node).items()
    }
    if isinstance(out.get("instructions"), str):
        out["instructions"] = with_the_needs_macros_line(out["instructions"])
    return out


def _running_version(node: Any) -> Any:
    """A recorded answer with each serverInfo's version swapped for the running one:
    ``bun run release`` bumps the root package.json, which both servers read."""
    if isinstance(node, list):
        return [_running_version(item) for item in cast(list[Any], node)]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {
        key: _running_version(value)
        for key, value in cast(dict[str, Any], node).items()
    }
    for key in _SERVER_INFO_KEYS:
        info = out.get(key)
        if isinstance(info, dict) and "version" in info:
            out[key] = {
                **cast(dict[str, Any], info),
                "version": package_version.version(),
            }
    return out


def _messages(text: str) -> list[Any]:
    """The JSON-RPC messages of an answer, a JSON body or an event stream."""
    if not text.startswith("event:"):
        return [json.loads(text)]
    return [
        json.loads(line.removeprefix("data: "))
        for line in text.splitlines()
        if line.startswith("data: ")
    ]


def _without_api_only(messages: list[Any]) -> list[Any]:
    """The answer's ``tools/list`` less the tools the api added after the
    recording (``API_ONLY_TOOLS``), which TS never listed."""
    kept: list[Any] = []
    for message in messages:
        if isinstance(message, dict):
            body = cast("dict[str, Any]", message)
            result = body.get("result")
            if isinstance(result, dict):
                listing = cast("dict[str, Any]", result)
                tools = listing.get("tools")
                if isinstance(tools, list):
                    message = {
                        **body,
                        "result": {
                            **listing,
                            "tools": [
                                t
                                for t in cast("list[dict[str, Any]]", tools)
                                if t.get("name") not in API_ONLY_TOOLS
                            ],
                        },
                    }
        kept.append(message)
    return kept


# What the tools answer beyond the recording, which is TS's: ``get_food``'s score for
# the caller's settings and its label, and the sources ``upsert_food`` no longer takes
# (``_without_estimate``).
_GET_FOOD_SCORE: dict[str, Any] = {
    "score": {"type": ["integer", "null"], "minimum": 0, "maximum": 100},
    "score_label": {"type": "string"},
}


def _without_estimate(tool: dict[str, Any]) -> dict[str, Any]:
    """``upsert_food``'s entry with ``estimate`` out of its ``nutrition_source``
    values: a typed estimate is ``manual``."""
    schema = cast("dict[str, Any]", tool["inputSchema"])
    source = cast("dict[str, Any]", schema["properties"]["nutrition_source"])
    values = cast("dict[str, Any]", source["anyOf"][0])
    assert "estimate" in values["enum"], "the recording lists estimate"
    narrowed = {**values, "enum": [v for v in values["enum"] if v != "estimate"]}
    return {
        **tool,
        "inputSchema": {
            **schema,
            "properties": {
                **schema["properties"],
                "nutrition_source": {
                    **source,
                    "anyOf": [narrowed, *source["anyOf"][1:]],
                },
            },
        },
    }


_RECORDED_LOG_MEAL_ITEMS = (
    "Foods and recipe portions that make up this meal. When present, the server "
    "computes calories and macros from catalog snapshots and ignores any totals you "
    "send (a warning is returned). Omit for a free-text / estimated meal — that path "
    "is unchanged."
)
# What ``log_meal`` says of ``items`` now: typed totals with no items log one serving
# of a food of that name, and totals sent with items are ignored with a warning, or
# refused while macros are required.
_QUICK_LOG_ITEMS = (
    "Foods and recipe portions that make up this meal. Calories and macros come from "
    "catalog snapshots; totals sent with items are ignored with a warning, or "
    "refused if macros are required. "
    "To log typed totals, omit items and send calories, protein_g, carbs_g and "
    "fat_g: one serving of a food of that name is logged, made if new. With fewer "
    "it logs only the totals, or is refused if macros are required."
)

# What ``update_meal`` says now, as the three places of the recorded text that change
# (recorded, now): its nutrition fields may be refused, so the backfill advice holds
# only where they are accepted, and two sentences that only urged filling them in go.
_UPDATE_MEAL_TEXT_CHANGES: tuple[tuple[str, str], ...] = (
    (
        "Only the fields you pass are changed, which also makes this the way to "
        "BACKFILL nutrition a meal was logged without: if a past meal has no fiber_g, "
        "sugar_g or (where it applies) caffeine_mg, estimate the value and pass just "
        "that field rather than telling the user the figure in prose.",
        "Only the fields you pass are changed. The nutrition fields may be refused: "
        "when macros are required a meal's totals are its items' sum, so change items "
        "instead, and a meal with no items changes only its time, type, description "
        "and notes. Where they are accepted, this also backfills nutrition a meal was "
        "logged without: pass just the missing fiber_g, sugar_g or (where it applies) "
        "caffeine_mg rather than telling the user the figure in prose.",
    ),
    (
        "Fiber, sugar and caffeine are tracked here alongside the headline macros, and "
        "they are only worth tracking if they are actually filled in.",
        "Fiber, sugar and caffeine are only worth tracking if they are actually "
        "filled in.",
    ),
    (
        "send them on EVERY meal, exactly as you already send protein, carbs and fat. "
        "Not knowing the exact figure is not a reason to leave one out \u2014 you do not "
        "know the exact protein either. Work in",
        "send them on EVERY meal, as you send protein, carbs and fat. Work in",
    ),
)


# And the three of its arguments' texts that change (argument, recorded, now): totals
# sent with items are ignored with a warning, or refused if macros are required, and
# fiber and sugar are no longer told to be passed on a meal logged without them, which
# the flag refuses.
_UPDATE_MEAL_ARGUMENT_TEXT_CHANGES: tuple[tuple[str, str, str], ...] = (
    (
        "items",
        "When present, totals are recomputed from snapshots and any totals you send "
        "are ignored.",
        "When present, totals are recomputed from snapshots; totals sent with items "
        "are ignored with a warning, or refused if macros are required.",
    ),
    (
        "fiber_g",
        "Every meal should carry one \u2014 pass it here for a meal logged without it, "
        "estimating from the ingredients if no label figure exists,",
        "Every meal should carry one: estimate from the ingredients if no label figure "
        "exists,",
    ),
    (
        "sugar_g",
        "Every meal should carry one \u2014 pass it here for a meal logged without it, "
        "estimating if there is no label figure,",
        "Every meal should carry one: estimate if there is no label figure,",
    ),
)


def _with_the_update_meal_text(tool: dict[str, Any]) -> dict[str, Any]:
    """``update_meal``'s entry with the description and argument texts the api says
    now."""
    said = cast("str", tool["description"])
    for recorded, now in _UPDATE_MEAL_TEXT_CHANGES:
        assert recorded in said, "the recording differs"
        said = said.replace(recorded, now, 1)
    schema = cast("dict[str, Any]", tool["inputSchema"])
    properties = cast("dict[str, Any]", schema["properties"])
    for argument, recorded, now in _UPDATE_MEAL_ARGUMENT_TEXT_CHANGES:
        before = cast("str", properties[argument]["description"])
        assert recorded in before, "the recording differs"
        properties = {
            **properties,
            argument: {
                **properties[argument],
                "description": before.replace(recorded, now, 1),
            },
        }
    return {
        **tool,
        "description": said,
        "inputSchema": {**schema, "properties": properties},
    }


# What ``log_meal`` says of fiber, sugar and caffeine now, as the places of the recorded
# text that change (recorded, now): the foods supply the numbers of a meal with items,
# which is refused totals while macros are required, so the nutrients are asked for on
# a meal logged without items, and the sentence that only repeated how to estimate
# fiber is gone.
_LOG_MEAL_TEXT_CHANGES: tuple[tuple[str, str], ...] = (
    (
        "Fiber, sugar and caffeine are tracked here alongside the headline macros, and "
        "they are only worth tracking if they are actually filled in.\n- fiber_g and "
        "sugar_g: send them on EVERY meal, exactly as you already send protein, carbs "
        "and fat. Not knowing the exact figure is not a reason to leave one out "
        "\u2014 you do not know the exact protein either. Work in",
        "With items the foods supply the numbers: send no totals. On a meal without "
        "items, fiber, sugar and caffeine are only worth tracking if they are "
        "actually filled in.\n- fiber_g and sugar_g: send them on EVERY such meal, as "
        "you send protein, carbs and fat. Work in",
    ),
    (
        "- caffeine_mg: decide it deliberately on every entry instead of defaulting",
        "- caffeine_mg: decide it deliberately on every such entry instead of "
        "defaulting",
    ),
    (
        "\nPutting '180 mg caffeine'",
        "\nWithout items, putting '180 mg caffeine'",
    ),
)

# And the three of its arguments' texts that change (argument, recorded, now).
_LOG_MEAL_ARGUMENT_TEXT_CHANGES: tuple[tuple[str, str, str], ...] = (
    (
        "fiber_g",
        "Dietary fiber in grams. Send this on every meal \u2014 treat it as mandatory "
        "alongside protein, carbs and fat, and estimate it rather than omitting it, "
        "because a missing value is not a zero and excludes the whole day from the "
        "user's fiber average and goal. Prefer",
        "Dietary fiber in grams, for a meal logged without items (with items the "
        "foods supply it: send no totals). Send it on every such meal, estimating "
        "rather than omitting it: a missing value is not a zero. Prefer",
    ),
    (
        "sugar_g",
        "Send this on every meal, estimating rather than omitting it: a missing value",
        "On a meal logged without items (with items the foods supply it: send no "
        "totals), send this on every such meal, estimating rather than omitting it: "
        "a missing value",
    ),
    (
        "caffeine_mg",
        "so decide it on every entry rather than skipping it by default:",
        "so on a meal logged without items (with items the foods supply it: send no "
        "totals) decide it on every entry rather than skipping it by default:",
    ),
)


def _with_the_log_meal_nutrient_texts(tool: dict[str, Any]) -> dict[str, Any]:
    """``log_meal``'s entry with the description and argument texts the api says now
    about fiber, sugar and caffeine."""
    said = cast("str", tool["description"])
    for recorded, now in _LOG_MEAL_TEXT_CHANGES:
        assert said.count(recorded) == 1, "the recording differs"
        said = said.replace(recorded, now, 1)
    schema = cast("dict[str, Any]", tool["inputSchema"])
    properties = cast("dict[str, Any]", schema["properties"])
    for argument, recorded, now in _LOG_MEAL_ARGUMENT_TEXT_CHANGES:
        before = cast("str", properties[argument]["description"])
        assert before.count(recorded) == 1, "the recording differs"
        properties = {
            **properties,
            argument: {
                **properties[argument],
                "description": before.replace(recorded, now, 1),
            },
        }
    return {
        **tool,
        "description": said,
        "inputSchema": {**schema, "properties": properties},
    }


def _with_the_quick_log_items(tool: dict[str, Any]) -> dict[str, Any]:
    """``log_meal``'s entry with the ``items`` text the api says now."""
    schema = cast("dict[str, Any]", tool["inputSchema"])
    items = cast("dict[str, Any]", schema["properties"]["items"])
    assert items["description"] == _RECORDED_LOG_MEAL_ITEMS, "the recording differs"
    return {
        **tool,
        "inputSchema": {
            **schema,
            "properties": {
                **schema["properties"],
                "items": {**items, "description": _QUICK_LOG_ITEMS},
            },
        },
    }


def _with_the_set_usual_product_text(tool: dict[str, Any]) -> dict[str, Any]:
    """``set_usual_product``'s entry with what the api says now of the meals a new
    usual reaches: those from today on follow it, the earlier ones do not."""
    said = cast("str", tool["description"])
    for recorded, now in (
        (
            "grocery lines and new meal logs read",
            "grocery lines and meals from today on read",
        ),
        ("already-logged meals never change", "earlier meals never change"),
    ):
        assert said.count(recorded) == 1, "the recording differs"
        said = said.replace(recorded, now, 1)
    return {**tool, "description": said}


def _with_get_food_score(messages: list[Any]) -> list[Any]:
    """A recorded ``tools/list`` with the score ``get_food``'s output now carries
    (``_GET_FOOD_SCORE``, last in its properties and in ``required``), without the
    ``estimate`` source ``upsert_food`` took, and with ``log_meal``'s new ``items``
    and nutrient texts and the new descriptions of ``update_meal`` and
    ``set_usual_product``."""
    changed: list[Any] = []
    for message in messages:
        if not isinstance(message, dict):
            changed.append(message)
            continue
        entry = cast("dict[str, Any]", message)
        result = entry.get("result")
        listed_tools = (
            cast("dict[str, Any]", result).get("tools")
            if isinstance(result, dict)
            else None
        )
        if isinstance(listed_tools, list):
            listed: list[dict[str, Any]] = []
            for tool in cast("list[dict[str, Any]]", listed_tools):
                if tool.get("name") == "get_food":
                    schema = cast("dict[str, Any]", tool["outputSchema"])
                    tool = {
                        **tool,
                        "outputSchema": {
                            **schema,
                            "properties": {**schema["properties"], **_GET_FOOD_SCORE},
                            "required": [*schema["required"], *_GET_FOOD_SCORE],
                        },
                    }
                if tool.get("name") == "upsert_food":
                    tool = _without_estimate(tool)
                if tool.get("name") == "log_meal":
                    tool = _with_the_log_meal_nutrient_texts(
                        _with_the_quick_log_items(tool)
                    )
                if tool.get("name") == "update_meal":
                    tool = _with_the_update_meal_text(tool)
                if tool.get("name") == "set_usual_product":
                    tool = _with_the_set_usual_product_text(tool)
                listed.append(tool)
            entry = {
                **entry,
                "result": {**cast("dict[str, Any]", result), "tools": listed},
            }
        changed.append(entry)
    return changed


@pytest.mark.parametrize("name", list(CASES))
async def test_mcp_answers_a_request_as_typescript_does(
    name: str, ts: dict[str, Answer]
) -> None:
    case = CASES[name]
    want = ts[name]
    app = create_app(make_settings(), viewer_resolver=_household)
    async with serving(app) as client:
        got = await client.request(
            case.method, "/mcp", headers=case.headers, content=case.body
        )
    assert got.status_code == want.status
    if want.status != 202:
        # A notification's 202 carries no body; its Content-Type is an accepted
        # difference (TS sends none).
        assert _media(got.headers.get("content-type")) == _media(
            want.headers.get("content-type")
        )
    if want.status == 200:
        # A served answer: the same messages (the two servers order a result's keys
        # differently).
        assert _without_api_only(_messages(got.text)) == _with_get_food_score(
            _with_the_needs_macros_line(_running_version(_messages(want.body)))
        )
    else:
        assert got.text == want.body
    assert got.headers.get("allow") == want.headers.get("allow")
