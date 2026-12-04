"""What TS's ``/mcp`` answers before a request reaches a server, as one pure function.

``entry(method, headers, text)`` is the TS route's own ladder (``handleMcp`` in
``apps/server/src/mcp/server.ts``, then the SDK's ``createMcpHandler``:
``classifyEntryRequest``, ``classifyInboundRequest``, ``serveModern``'s checks and the
legacy transport's Accept check), ported from ``@modelcontextprotocol/server`` 2.4.0.
It returns either the answer TS gives (``Refused``) or the era the request is served
in, with the header values the Python transports should read (``Served``):

* a method other than POST is a 405;
* a Content-Type that is not ``application/json`` is a 415;
* an empty or unparseable body goes to the legacy transport: 406 for a bad Accept,
  else ``Parse error: Invalid JSON``;
* a batch, a body that is no JSON-RPC message, an envelope that does not hold, and
  headers that disagree with the body are refused as the classifier refuses them;
* a modern request naming a revision this server does not serve, or missing a
  standard header, is refused as ``serveModern`` refuses it;
* ``subscriptions/listen`` is refused as TS's listen router refuses it here (no
  stream is ever offered);
* a legacy request with a bad Accept is the legacy transport's 406;
* a legacy request other than ``initialize`` naming a revision the legacy transport
  does not serve is its 400 (``validateProtocolVersion``).

Each answer also names what TS's access line logs for it: the era once the SDK has
picked one (``era``), and the client's own ``name/version`` when the protocol carried
it (``Served.client``).

A body too deep for Python's parser is ``Served`` unchanged, with no era: the
transports answer it as they always have.

The Python transports are stricter than TS's in places TS is not (Accept on the
modern path, Content-Type parameters, whitespace round a header): ``Served.headers``
holds the values that let them serve what TS serves.
"""

import base64
import binascii
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal, cast

from foodable_api.core.js_number import js_json
from foodable_api.core.js_text import js_trim, json_stringify

PROTOCOL_VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
CLIENT_CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"
CLIENT_INFO_KEY = "io.modelcontextprotocol/clientInfo"
LOG_LEVEL_KEY = "io.modelcontextprotocol/logLevel"
FIRST_MODERN_VERSION = "2026-07-28"
SUPPORTED_MODERN_VERSIONS = ("2026-07-28",)
# The revisions TS's legacy transport serves (the server's, given at ``connect``).
SUPPORTED_LEGACY_VERSIONS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
    "2024-10-07",
)
# A legacy revision TS serves that the Python transport does not know, and the
# revision it is served as there (the handshake still names the one asked for).
TRANSPORT_REVISION = {"2024-10-07": "2024-11-05"}

# ``Response.json`` in Bun, and the legacy transport's own answers.
ENTRY_JSON = "application/json;charset=utf-8"
TRANSPORT_JSON = "application/json"

_LOG_LEVELS = (
    "debug",
    "info",
    "notice",
    "warning",
    "error",
    "critical",
    "alert",
    "emergency",
)
_MAX_SAFE_INTEGER = 2**53 - 1
_NAME_SOURCE = {
    "tools/call": "name",
    "prompts/get": "name",
    "resources/read": "uri",
    "tasks/get": "taskId",
    "tasks/update": "taskId",
    "tasks/cancel": "taskId",
}
_BASE64_CANONICAL = re.compile(
    r"(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?"
)
# The SDK's ``LADDER_ERROR_HTTP_STATUS``: a modern answer's status from its error
# code. Any other code (a handler's -32602 among them) is in-band, a 200.
_MODERN_ERROR_STATUS = {
    -32700: 400,
    -32600: 400,
    -32601: 404,
    -32022: 400,
    -32021: 400,
    -32020: 400,
}

_SERVED_ACCEPT = "application/json, text/event-stream"


@dataclass(frozen=True, slots=True)
class Refused:
    """TS's answer: a status, a JSON body and its Content-Type, and the era TS's
    access line names for it (None: refused before the SDK picked one)."""

    status: int
    body: bytes
    content_type: str
    allow_post: bool = False
    era: Literal["legacy", "modern"] | None = None


@dataclass(frozen=True, slots=True)
class Served:
    """Served in ``era`` (None: unclassified), reading ``headers`` in place of the
    request's own values of those names. ``client`` is the client's ``name/version``
    as TS's access line logs it, when the request carried it."""

    era: Literal["legacy", "modern"] | None
    headers: dict[str, str] = field(default_factory=lambda: {})
    client: str | None = None


def modern_status(code: int) -> int:
    """The status TS gives a modern-era answer carrying error ``code``."""
    return _MODERN_ERROR_STATUS.get(code, 200)


def entry(method: str, headers: Mapping[str, str], text: str) -> Refused | Served:
    """TS's answer to ``method /mcp`` with ``headers`` (repeated ones joined with
    ", ", as ``Headers.get`` joins them; names lower-case) and body ``text`` (as
    ``TextDecoder`` read it), or how the request is served."""
    if method != "POST":
        return _not_allowed()
    if not _is_json_content_type(headers.get("content-type")):
        return _refused(
            415, -32000, "Unsupported Media Type: Content-Type must be application/json"
        )
    try:
        body = _parse(text)
    except RecursionError:
        return Served(None)
    if body is _UNPARSEABLE:
        if not _accepts_both(headers):
            return replace(_not_acceptable(), era="legacy")
        return Refused(
            400,
            _error(-32700, "Parse error: Invalid JSON", None),
            TRANSPORT_JSON,
            era="legacy",
        )
    outcome = _classify(headers, body)
    if isinstance(outcome, Refused):
        return outcome
    if outcome == "legacy":
        return _serve_legacy(headers, body)
    return _serve_modern(headers, cast(dict[str, Any], body))


# --- the steps ------------------------------------------------------------------

_UNPARSEABLE: Any = object()


def _refuse_constant(token: str) -> Any:
    raise ValueError(token)


def _parse(text: str) -> Any:
    """``JSON.parse(text)``, or ``_UNPARSEABLE`` where it throws (an empty body
    included). ``NaN`` and ``Infinity`` are not JSON."""
    if not text:
        return _UNPARSEABLE
    try:
        return json.loads(text, parse_constant=_refuse_constant)
    except ValueError:
        return _UNPARSEABLE


def _is_json_content_type(header: str | None) -> bool:
    """The SDK's ``isJsonContentType``: the media type, parameters ignored."""
    if header is None:
        return False
    return js_trim(header.split(";", 1)[0]).lower() == "application/json"


def _accepts_both(headers: Mapping[str, str]) -> bool:
    accept = headers.get("accept", "")
    return "application/json" in accept and "text/event-stream" in accept


def _strip_ows(value: str) -> str:
    return value.strip(" \t")


def _standard_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {
        name: _strip_ows(headers[name])
        for name in ("mcp-protocol-version", "mcp-method", "mcp-name")
        if name in headers
    }


def _normalized(headers: Mapping[str, str], **extra: str) -> dict[str, str]:
    return {"content-type": "application/json", **_standard_headers(headers), **extra}


def _classify(
    headers: Mapping[str, str], body: Any
) -> Refused | Literal["legacy", "modern"]:
    """``classifyInboundRequest`` for a POST with a JSON body."""
    standard = _standard_headers(headers)
    if isinstance(body, list):
        return _classify_batch(cast(list[Any], body))
    if _is_result(body) or _is_error(body):
        return "legacy"
    if _is_request(body):
        return _classify_request(standard, cast(dict[str, Any], body))
    if _is_notification(body):
        return _classify_notification(standard, cast(dict[str, Any], body))
    return _rejection(
        400,
        -32600,
        "Bad Request: the request body is not a valid JSON-RPC message",
        body,
    )


def _classify_batch(body: list[Any]) -> Refused | Literal["legacy"]:
    if not body:
        return _rejection(400, -32600, "Bad Request: empty JSON-RPC batch", body)
    for element in body:
        found = _obj(element)
        params = found.get("params") if found is not None else None
        if _has_claim(params):
            return _rejection(
                400,
                -32600,
                "Bad Request: JSON-RPC batches may not contain requests for protocol "
                "revision 2026-07-28 or later",
                body,
            )
        if not (
            _is_request(element)
            or _is_notification(element)
            or _is_result(element)
            or _is_error(element)
        ):
            return _rejection(
                400,
                -32600,
                "Bad Request: JSON-RPC batch contains an invalid message",
                body,
            )
    return "legacy"


def _classify_request(
    standard: Mapping[str, str], body: dict[str, Any]
) -> Refused | Literal["legacy", "modern"]:
    params = body.get("params")
    method: str = body["method"]
    header_version = standard.get("mcp-protocol-version")
    header_modern = header_version is not None and _is_modern(header_version)
    if method == "initialize" and not _valid_modern_claim(params):
        if header_modern:
            return _mismatch(
                cast(str, header_version),
                "an initialize request (legacy handshake) was sent with a modern "
                "MCP-Protocol-Version header",
                body,
            )
        return "legacy"
    if _has_claim(params):
        meta = cast(dict[str, Any], _meta_of(params))
        issues = _envelope_issues(meta)
        if issues:
            key, problem = issues[0]
            return _rejection(
                400,
                -32602,
                f"Invalid _meta envelope for protocol revision 2026-07-28: {key}: {problem}",
                body,
                {"envelope": {"key": key, "problem": problem}},
            )
        claimed = _claim_version(params)
        if (
            header_version is not None
            and claimed is not None
            and header_version != claimed
        ):
            return _mismatch(
                header_version,
                f"the body envelope names protocol version {claimed} but the "
                f"MCP-Protocol-Version header names {header_version}",
                body,
            )
        method_header = standard.get("mcp-method")
        if method_header is not None and method_header != method:
            return _mismatch(
                method_header,
                f"the body names method {method} but the Mcp-Method header names "
                f"{method_header}",
                body,
            )
        return "modern"
    if header_modern:
        meta = _meta_of(params)
        if meta is None:
            missing = ["_meta"]
        else:
            missing = [
                key for key, problem in _envelope_issues(meta) if problem == "missing"
            ]
            missing = missing or [PROTOCOL_VERSION_KEY]
        return _rejection(
            400,
            -32602,
            f"Invalid params: the MCP-Protocol-Version header names protocol revision "
            f"{header_version}, but the request is missing the required per-request "
            f"envelope key(s): {', '.join(missing)}",
            body,
            {"envelope": {"missing": missing}},
        )
    return "legacy"


def _classify_notification(
    standard: Mapping[str, str], body: dict[str, Any]
) -> Refused | Literal["legacy", "modern"]:
    params = body.get("params")
    method: str = body["method"]
    header_version = standard.get("mcp-protocol-version")
    method_header = standard.get("mcp-method")
    if _has_claim(params):
        claimed = _claim_version(params)
        if claimed is None:
            meta = cast(dict[str, Any], _meta_of(params))
            issue = next(
                (i for i in _envelope_issues(meta) if i[0] == PROTOCOL_VERSION_KEY),
                (PROTOCOL_VERSION_KEY, "expected a protocol version string"),
            )
            return _rejection(
                400,
                -32602,
                f"Invalid _meta envelope for protocol revision 2026-07-28: "
                f"{issue[0]}: {issue[1]}",
                body,
                {"envelope": {"key": issue[0], "problem": issue[1]}},
            )
        if header_version is not None and header_version != claimed:
            return _mismatch(
                header_version,
                f"the notification envelope names protocol version {claimed} but the "
                f"MCP-Protocol-Version header names {header_version}",
                body,
            )
        if (
            _is_modern(claimed)
            and method_header is not None
            and method_header != method
        ):
            return _notification_method_mismatch(method_header, method, body)
        return "modern"
    if header_version is not None and _is_modern(header_version):
        if method_header is not None and method_header != method:
            return _notification_method_mismatch(method_header, method, body)
        return "modern"
    return "legacy"


def _serve_legacy(headers: Mapping[str, str], body: Any) -> Refused | Served:
    """The legacy transport's own checks: Accept, then (for anything but
    ``initialize``) the ``MCP-Protocol-Version`` header against its revisions."""
    if not _accepts_both(headers):
        return replace(_not_acceptable(), era="legacy")
    version = _standard_headers(headers).get("mcp-protocol-version")
    known = version is None or version in SUPPORTED_LEGACY_VERSIONS
    # The Python transport is handed a revision it knows.
    extra = {}
    if version is not None and version in TRANSPORT_REVISION:
        extra = {"mcp-protocol-version": TRANSPORT_REVISION[version]}
    if _is_initialize_request(body):
        # ``initialize`` is not checked: the handshake negotiates from the body as
        # TS's does.
        if not known:
            extra = {"mcp-protocol-version": SUPPORTED_LEGACY_VERSIONS[0]}
        return Served("legacy", _normalized(headers, **extra), _legacy_client(body))
    if not known:
        message = (
            f"Bad Request: Unsupported protocol version: {version} (supported "
            f"versions: {', '.join(SUPPORTED_LEGACY_VERSIONS)})"
        )
        return Refused(400, _error(-32000, message, None), TRANSPORT_JSON, era="legacy")
    return Served("legacy", _normalized(headers, **extra))


def _serve_modern(headers: Mapping[str, str], body: dict[str, Any]) -> Refused | Served:
    """``serveModern``'s own checks, before a server is built."""
    standard = _standard_headers(headers)
    params = body.get("params")
    claimed = (
        _claim_version(params)
        if _has_claim(params)
        else standard.get("mcp-protocol-version")
    )
    if claimed is None or claimed not in SUPPORTED_MODERN_VERSIONS:
        requested = claimed if claimed is not None else "unknown"
        return _refused(
            400,
            -32022,
            f"Unsupported protocol version: {requested}",
            {"supported": list(SUPPORTED_MODERN_VERSIONS), "requested": requested},
            _echoable_id(body),
        )
    if "id" in body:
        refused = _standard_header_refusal(standard, body)
        if refused is not None:
            return refused
        if body["method"] == "subscriptions/listen":
            return Refused(
                200,
                _error(-32603, "Subscription limit reached", None, body["id"]),
                ENTRY_JSON,
                era="modern",
            )
    client = (
        format_client_id(_meta_of(params), CLIENT_INFO_KEY) if "id" in body else None
    )
    return Served("modern", _normalized(headers, accept=_SERVED_ACCEPT), client)


# --- the client, for the access line ------------------------------------------

# ``client-id.ts``: each field is cut to this many characters.
_CLIENT_FIELD_LENGTH = 40


def _clean_client_field(value: str) -> str:
    """``clean`` in ``client-id.ts``: every UTF-16 unit outside printable ASCII is
    "_" (an astral character is two), each run of spaces one "_", cut to 40."""
    units = "".join(
        char if 0x20 <= ord(char) <= 0x7E else "_" * (2 if ord(char) > 0xFFFF else 1)
        for char in value
    )
    # Only printable ASCII is left, so the one character ``\s`` still matches is the
    # space.
    return re.sub(" +", "_", units)[:_CLIENT_FIELD_LENGTH]


def format_client_id(holder: Any, key: str) -> str | None:
    """``formatClientId(holder[key])``: the client's ``name/version`` (``name`` alone
    without a version), or None when it names no client. Only an ``Implementation``
    the SDK accepts (a string name and version) is one it reports."""
    found = _obj(holder)
    info = _obj(found.get(key)) if found is not None else None
    if info is None:
        return None
    name, version = info.get("name"), info.get("version")
    if not isinstance(name, str) or not isinstance(version, str):
        return None
    cleaned = _clean_client_field(name)
    if not cleaned:
        return None
    tail = _clean_client_field(version)
    return f"{cleaned}/{tail}" if tail else cleaned


def _is_initialize_request(body: Any) -> bool:
    """``isInitializeRequest``: an ``initialize`` whose params the SDK's schema takes
    (a protocol version, capabilities, and a client with a string name and version)."""
    request = _obj(body)
    params = _obj(request.get("params")) if request is not None else None
    if request is None or request.get("method") != "initialize" or params is None:
        return False
    info = _obj(params.get("clientInfo"))
    return (
        isinstance(params.get("protocolVersion"), str)
        and isinstance(params.get("capabilities"), dict)
        and info is not None
        and isinstance(info.get("name"), str)
        and isinstance(info.get("version"), str)
    )


def _legacy_client(body: Any) -> str | None:
    """The client a legacy request names: only an ``initialize`` request carries it
    to ``getClientVersion``."""
    request = _obj(body)
    if request is None or not _is_initialize_request(request) or "id" not in request:
        return None
    return format_client_id(request["params"], "clientInfo")


def _standard_header_refusal(
    standard: Mapping[str, str], body: dict[str, Any]
) -> Refused | None:
    """``validateStandardRequestHeaders`` for a modern request."""
    method: str = body["method"]
    if "mcp-protocol-version" not in standard:
        claimed = _claim_version(body.get("params"))
        return _mismatch(
            "(missing)",
            "the body carries a modern per-request envelope but the required "
            "MCP-Protocol-Version header is absent"
            if claimed is None
            else f"the body envelope names protocol version {claimed} but the required "
            "MCP-Protocol-Version header is absent",
            body,
        )
    if "mcp-method" not in standard:
        return _mismatch(
            "(missing)",
            f"the body names method {method} but the required Mcp-Method header is absent",
            body,
        )
    source = _NAME_SOURCE.get(method)
    if source is None:
        return None
    params = _obj(body.get("params"))
    raw = params.get(source) if params is not None else None
    value = raw if isinstance(raw, str) else None
    name_header = standard.get("mcp-name")
    if name_header is None:
        if value is None:
            return None
        return _mismatch(
            "(missing)",
            f'the body carries params.{source}="{value}" but the required Mcp-Name '
            "header is absent",
            body,
        )
    decoded = _decode_param_value(name_header)
    if decoded is None:
        return _mismatch(
            name_header,
            "the Mcp-Name header carries an invalid Base64 sentinel value",
            body,
        )
    if value is not None and decoded != value:
        return _mismatch(
            name_header,
            f'the body carries params.{source}="{value}" but the Mcp-Name header names '
            f'"{decoded}"',
            body,
        )
    return None


# --- the envelope ---------------------------------------------------------------


def _is_modern(version: str) -> bool:
    return version >= FIRST_MODERN_VERSION


def _meta_of(params: Any) -> dict[str, Any] | None:
    if not isinstance(params, dict):
        return None
    meta = cast(dict[str, Any], params).get("_meta")
    return cast(dict[str, Any], meta) if isinstance(meta, dict) else None


def _has_claim(params: Any) -> bool:
    meta = _meta_of(params)
    return meta is not None and PROTOCOL_VERSION_KEY in meta


def _claim_version(params: Any) -> str | None:
    meta = _meta_of(params)
    value = meta.get(PROTOCOL_VERSION_KEY) if meta is not None else None
    return value if isinstance(value, str) else None


def _valid_modern_claim(params: Any) -> bool:
    claimed = _claim_version(params)
    meta = _meta_of(params)
    return (
        _has_claim(params)
        and claimed is not None
        and _is_modern(claimed)
        and meta is not None
        and not _envelope_issues(meta)
    )


def _envelope_issues(meta: dict[str, Any]) -> list[tuple[str, str]]:
    """The 2026 codec's ``validateEnvelopeMeta``: missing keys first, then the type
    of each present key. (Problems inside a well-typed client info or capabilities
    object are left to the transport.)"""
    issues = [
        (key, "missing")
        for key in (PROTOCOL_VERSION_KEY, CLIENT_CAPABILITIES_KEY)
        if key not in meta
    ]
    expected = (
        (PROTOCOL_VERSION_KEY, "string"),
        (CLIENT_INFO_KEY, "object"),
        (CLIENT_CAPABILITIES_KEY, "object"),
    )
    for key, kind in expected:
        if key in meta and zod_type(meta[key]) != kind:
            issues.append(
                (
                    key,
                    f"Invalid input: expected {kind}, received {zod_type(meta[key])}",
                )
            )
    if LOG_LEVEL_KEY in meta and meta[LOG_LEVEL_KEY] not in _LOG_LEVELS:
        options = "|".join(f'"{level}"' for level in _LOG_LEVELS)
        issues.append((LOG_LEVEL_KEY, f"Invalid option: expected one of {options}"))
    return issues


def zod_type(value: Any) -> str:
    """The type name Zod's "received …" names for a JSON value."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def _decode_param_value(value: str) -> str | None:
    """The SDK's ``decodeMcpParamValue``: a ``=?base64?…?=`` sentinel decoded."""
    if not (value.startswith("=?base64?") and value.endswith("?=")):
        return value
    encoded = value[9:-2]
    if not _BASE64_CANONICAL.fullmatch(encoded):
        return None
    try:
        return base64.b64decode(encoded, validate=True).decode("utf-8")
    except binascii.Error, UnicodeDecodeError:
        return None


# --- JSON-RPC shapes (the SDK's strict schemas) ---------------------------------


def _is_id(value: Any) -> bool:
    if isinstance(value, str):
        return True
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return float(value).is_integer() and abs(value) <= _MAX_SAFE_INTEGER


def _is_params(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    if "_meta" not in value:
        return True
    meta = cast(dict[str, Any], value)["_meta"]
    if not isinstance(meta, dict):
        return False
    meta = cast(dict[str, Any], meta)
    if "progressToken" in meta and not _is_id(meta["progressToken"]):
        return False
    if "io.modelcontextprotocol/related-task" not in meta:
        return True
    related = meta["io.modelcontextprotocol/related-task"]
    return isinstance(related, dict) and isinstance(
        cast(dict[str, Any], related).get("taskId"), str
    )


def _obj(value: Any) -> dict[str, Any] | None:
    return cast(dict[str, Any], value) if isinstance(value, dict) else None


def _is_request(value: Any) -> bool:
    v = _obj(value)
    return (
        v is not None
        and set(v) <= {"jsonrpc", "id", "method", "params"}
        and v.get("jsonrpc") == "2.0"
        and "id" in v
        and _is_id(v["id"])
        and isinstance(v.get("method"), str)
        and ("params" not in v or _is_params(v["params"]))
    )


def _is_notification(value: Any) -> bool:
    v = _obj(value)
    return (
        v is not None
        and set(v) <= {"jsonrpc", "method", "params"}
        and v.get("jsonrpc") == "2.0"
        and isinstance(v.get("method"), str)
        and ("params" not in v or _is_params(v["params"]))
    )


def _is_result(value: Any) -> bool:
    v = _obj(value)
    if not (
        v is not None
        and set(v) <= {"jsonrpc", "id", "result"}
        and v.get("jsonrpc") == "2.0"
        and "id" in v
        and _is_id(v["id"])
    ):
        return False
    result = _obj(v.get("result"))
    return result is not None and (
        "_meta" not in result or isinstance(result["_meta"], dict)
    )


def _is_error(value: Any) -> bool:
    v = _obj(value)
    if not (
        v is not None
        and set(v) <= {"jsonrpc", "id", "error"}
        and v.get("jsonrpc") == "2.0"
        and ("id" not in v or _is_id(v["id"]))
    ):
        return False
    error = _obj(v.get("error"))
    if error is None:
        return False
    code = error.get("code")
    return (
        not isinstance(code, bool)
        and isinstance(code, int | float)
        and float(code).is_integer()
        and abs(code) <= _MAX_SAFE_INTEGER
        and isinstance(error.get("message"), str)
    )


# --- answers --------------------------------------------------------------------


def _echoable_id(body: Any) -> Any:
    """The SDK's ``echoableRequestId``."""
    found = _obj(body)
    if found is None or not isinstance(found.get("method"), str):
        return None
    request_id = found.get("id")
    if isinstance(request_id, str):
        return request_id
    if isinstance(request_id, int | float) and not isinstance(request_id, bool):
        return request_id
    return None


def _error(code: int, message: str, data: Any, request_id: Any = None) -> bytes:
    """``{"jsonrpc","error","id"}`` as the SDK's ``jsonRpcErrorResponse`` writes it."""
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    payload = {"jsonrpc": "2.0", "error": error, "id": request_id}
    return json_stringify(js_json(payload)).encode()


def _refused(
    status: int, code: int, message: str, data: Any = None, request_id: Any = None
) -> Refused:
    return Refused(status, _error(code, message, data, request_id), ENTRY_JSON)


def _rejection(
    status: int, code: int, message: str, body: Any, data: Any = None
) -> Refused:
    return _refused(status, code, message, data, _echoable_id(body))


def _mismatch(header: str, said: str, body: Any) -> Refused:
    return _rejection(
        400,
        -32020,
        f"Bad Request: the request headers and body disagree: {said}",
        body,
        {"mismatch": {"header": header, "body": said}},
    )


def _notification_method_mismatch(header: str, method: str, body: Any) -> Refused:
    return _mismatch(
        header,
        f"the notification body names method {method} but the Mcp-Method header names "
        f"{header}",
        body,
    )


def _not_acceptable() -> Refused:
    return Refused(
        406,
        _error(
            -32000,
            "Not Acceptable: Client must accept both application/json and text/event-stream",
            None,
        ),
        TRANSPORT_JSON,
    )


def _not_allowed() -> Refused:
    """``handleMcp``'s own 405: this route offers no SSE stream and no session."""
    body = {
        "jsonrpc": "2.0",
        "id": None,
        "error": {
            "code": -32000,
            "message": "Method Not Allowed: this endpoint serves POST only and offers "
            "no SSE stream",
        },
    }
    return Refused(405, json_stringify(body).encode(), TRANSPORT_JSON, allow_post=True)


__all__ = [
    "Refused",
    "Served",
    "entry",
    "format_client_id",
    "modern_status",
    "zod_type",
]
