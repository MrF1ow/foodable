"""Talk JSON-RPC to /mcp in either protocol era, the way a client does."""

import json
import re
from typing import Any

import httpx

ERA_2025 = "2025-11-25"
ERA_2026 = "2026-07-28"
ERAS = (ERA_2025, ERA_2026)

_ids = iter(range(1, 1_000_000))

_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def js_json_body(message: Any) -> bytes:
    """``JSON.stringify(message)`` as UTF-8, the body a JavaScript client sends: a
    lone surrogate (a string a JSON escape can hold, UTF-8 cannot) is escaped."""
    text = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
    return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m.group(0)):04x}", text).encode()


def parse_body(res: httpx.Response) -> dict[str, Any]:
    """The JSON-RPC message of a reply, plain JSON or one server-sent event."""
    if res.headers.get("content-type", "").startswith("text/event-stream"):
        data = [
            line.removeprefix("data: ")
            for line in res.text.splitlines()
            if line.startswith("data: ")
        ]
        assert len(data) == 1, res.text
        return json.loads(data[0])
    return json.loads(res.text)


async def rpc(
    client: httpx.AsyncClient,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    era: str,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """POST one JSON-RPC request to /mcp; the era sets the headers and _meta it needs."""
    params = dict(params or {})
    sent = {
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
        "mcp-protocol-version": era,
        **(headers or {}),
    }
    if era == ERA_2026:
        sent["mcp-method"] = method
        if method == "tools/call":
            sent["mcp-name"] = params["name"]
        elif method == "resources/read":
            sent["mcp-name"] = params["uri"]
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": ERA_2026,
            "io.modelcontextprotocol/clientCapabilities": {},
            **params.get("_meta", {}),
        }
    return await client.post(
        "/mcp",
        headers=sent,
        content=js_json_body(
            {"jsonrpc": "2.0", "id": next(_ids), "method": method, "params": params}
        ),
    )


async def result(
    client: httpx.AsyncClient,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    era: str,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    res = await rpc(client, method, params, era=era, headers=headers)
    assert res.status_code == 200, res.text
    body = parse_body(res)
    assert "error" not in body, body
    return body["result"]


def initialize_params() -> dict[str, Any]:
    return {
        "protocolVersion": ERA_2025,
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0"},
    }


def schema_text(entry: dict[str, Any]) -> dict[str, dict[str, str]]:
    """The exact JSON text of every part of an entry's two schemas, root key by root key.

    The SDK writes a ``tools/list`` result through the protocol's own models, which
    puts a tool entry's keys and a schema's root keys (``$schema``, ``properties``,
    ``required``, ``type``) in the specification's order, per era. Everything below
    those, down to the order of an argument's own keys, is the recorded text. Comparing
    this is byte for byte at every level a library does not own.
    """
    sides: dict[str, dict[str, Any]] = {
        side: entry.get(side) or {} for side in ("inputSchema", "outputSchema")
    }
    return {
        side: {key: json.dumps(value) for key, value in schema.items()}
        for side, schema in sides.items()
    }
