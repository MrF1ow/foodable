"""HTTP concerns every route shares: security headers, body limit, CORS, shutdown
gate and access log (I2). Pure ASGI, so nothing buffers an MCP stream.

Ported from ``apps/server/src/index.ts``: the same headers, the same 1 MB limit and
the same origin rules, so a browser or an agent sees one behaviour from either server.
"""

import ipaddress
import json
import logging
import re
import time
from collections.abc import Sequence
from typing import Any, cast
from urllib.parse import unquote

from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from foodable_api.core.config import Settings
from foodable_api.core.errors import ApiError, Code, problem_response
from foodable_api.core.js_number import math_round
from foodable_api.core.js_text import SurrogateMarks, js_trim, text_decoder_decode
from foodable_api.core.mcp_entry import Refused, Served, entry, modern_status

logger = logging.getLogger("foodable.http")

BODY_LIMIT_BYTES = 1024 * 1024
HEALTH_PATHS = frozenset({"/healthz", "/readyz"})

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval'; "
    "connect-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; "
    "img-src 'self' data:; worker-src 'self'; manifest-src 'self'; "
    "frame-ancestors 'none'"
)
LOOPBACK_ORIGIN = r"^https?://(localhost|127\.0\.0\.1)(:[0-9]+)?$"
CORS_METHODS = ["GET", "POST", "DELETE", "OPTIONS"]
CORS_EXPOSED_HEADERS = ["Mcp-Session-Id", "Mcp-Protocol-Version", "Content-Type"]
CORS_MAX_AGE = 86400


class ShutdownGate:
    """Flipped when the process is told to stop; from then on every request is refused."""

    def __init__(self) -> None:
        self._set = False

    def begin(self) -> None:
        self._set = True

    @property
    def is_set(self) -> bool:
        return self._set


def mask_ip(ip: str | None) -> str:
    """A subnet only (``203.0.113.x``), never a full address, for the access log."""
    if not ip or ip == "unknown":
        return "-"
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return "-"
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        else:
            head = address.exploded.split(":")[:3]
            return ":".join(part.lstrip("0") or "0" for part in head) + ":x"
    octets = str(address).split(".")
    return f"{octets[0]}.{octets[1]}.{octets[2]}.x"


def redact_path_for_access_log(path: str) -> str:
    """A path safe to print: the token of ``/exports/<token>`` and ``/s/<token>`` goes.

    The match runs on the path the router sees (one percent-decode, ``%25`` kept
    encoded) with repeated slashes collapsed and case ignored, so no spelling of the
    first segment logs a token.
    """
    decoded = unquote(path.replace("%25", "%2525")) if "%" in path else path
    parts = re.sub(r"/{2,}", "/", decoded).split("/")
    first = parts[1] if len(parts) > 1 else ""
    if "/".join(parts[2:]):
        if first.lower() == "exports":
            return "/exports/[redacted]"
        if first.lower() == "s":
            return "/s/[redacted]"
    return path


def _raw_path(scope: Scope) -> str:
    """The path as the client sent it: the redaction decodes it once itself."""
    raw = scope.get("raw_path")
    return raw.decode("latin-1") if isinstance(raw, bytes) else str(scope["path"])


class AccessLogMiddleware:
    """One ``[req]`` line per request: method, path, status, duration, masked address."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in HEALTH_PATHS:
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        status = 500

        async def send_and_note(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_and_note)
        finally:
            if not scope.get(SUPPRESS_ACCESS_LOG):
                _log_request(scope, status, started)


# Set in the scope by the ``/mcp`` auth gate on a banned client's 429, which would
# otherwise outnumber real traffic in the log (``suppressAccessLog`` in TS).
SUPPRESS_ACCESS_LOG = "foodable.suppress_access_log"


# Set in the scope by ``McpBodyTextMiddleware``: the era ``/mcp`` served a request in
# and the client's ``name/version``, for the access line (TS's ``mcpEra`` and
# ``mcpClient``). The era is how anyone can tell when the 2025-11-25 leg can retire.
MCP_ERA = "foodable.mcp_era"
MCP_CLIENT = "foodable.mcp_client"


def _log_request(scope: Scope, status: int, started: float) -> None:
    client = scope.get("client")
    ms = int(math_round((time.perf_counter() - started) * 1000))
    era = scope.get(MCP_ERA)
    app = scope.get(MCP_CLIENT)
    logger.info(
        "[req] %s %s %d %dms ip=%s%s%s",
        scope["method"],
        redact_path_for_access_log(_raw_path(scope)),
        status,
        ms,
        mask_ip(client[0] if client else None),
        f" era={era}" if era else "",
        f" client={app}" if app else "",
    )


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                if "x-frame-options" not in headers:
                    headers["X-Frame-Options"] = "DENY"
                if "content-security-policy" not in headers:
                    headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
                headers["Referrer-Policy"] = "no-referrer"
            await send(message)

        await self.app(scope, receive, send_with_headers)


class BodyTooLargeError(HTTPException):
    """A streamed body went over the limit: a 413, in the framework's own error type.

    FastAPI turns any other exception raised while it parses a JSON body into a 400
    (``routing.py``: "There was an error parsing the body") and passes an
    ``HTTPException`` through, so this one reaches the error handler as a 413.
    """

    def __init__(self) -> None:
        super().__init__(status_code=413)


class BodyLimitMiddleware:
    """Refuse a request body over ``limit`` bytes, declared or streamed.

    On ``/mcp`` a body sent with no Content-Length (or chunked) is read whole here,
    as TS's ``bodyLimit`` reads it, so one over the limit is refused before the auth
    gate and every other middleware, whatever the method. Elsewhere a streamed body
    is counted as the route reads it.
    """

    def __init__(self, app: ASGIApp, limit: int = BODY_LIMIT_BYTES) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = MutableHeaders(scope=scope)
        declared = headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > self.limit:
            await self._refuse(scope, receive, send)
            return
        if scope["path"] == "/mcp" and (
            declared is None or "transfer-encoding" in headers
        ):
            await self._read_whole(scope, receive, send)
            return

        received = 0
        responded = False

        async def counting_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.limit:
                    raise BodyTooLargeError
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal responded
            if message["type"] == "http.response.start":
                responded = True
            await send(message)

        try:
            await self.app(scope, counting_receive, tracking_send)
        except BodyTooLargeError:
            if responded:
                raise
            await self._refuse(scope, receive, send)

    async def _read_whole(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Read the body before the rest of the stack runs; refuse it once it goes
        over the limit, or hand it on in the chunks it came in."""
        read: list[Message] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                await self.app(scope, _replay(read, message, receive), send)
                return
            size += len(message.get("body", b""))
            if size > self.limit:
                await self._refuse(scope, receive, send)
                return
            read.append(message)
            if not message.get("more_body", False):
                break
        await self.app(scope, _replay(read, None, receive), send)

    @staticmethod
    async def _refuse(scope: Scope, receive: Receive, send: Send) -> None:
        await too_large(scope)(scope, receive, send)


# ``/mcp`` keeps TS's own 413 (``bodyLimit``'s ``onError`` in ``index.ts``), the
# flat JSON every connected agent has seen; the other paths answer a problem.
_MCP_TOO_LARGE = b'{"error":"payload_too_large"}'


def too_large(scope: Scope) -> Response:
    """The 413 for a body over the limit, on ``scope``'s path."""
    if scope.get("path") == "/mcp":
        response = Response(_MCP_TOO_LARGE, 413)
        response.headers["content-type"] = "application/json"
        return response
    return problem_response(ApiError(Code.payload_too_large))


SURROGATE_MARKS = "foodable.surrogate_marks"
"""The scope key of an /mcp request's ``js_text.SurrogateMarks``."""

# A JSON string (an unterminated one runs to the end), or a bare constant. Possessive,
# so one linear pass, with no recursion however deep the body nests.
_STRING_OR_CONSTANT = re.compile(r'"(?:[^"\\]++|\\.)*+"?|NaN|Infinity', re.DOTALL)


def has_bare_constant(text: str) -> bool:
    """Whether ``text`` holds a bare ``NaN``, ``Infinity`` or ``-Infinity`` token
    outside a string, which Python's parsers take and ``JSON.parse`` refuses. Only
    those tokens count; any other fault is left for the transport to report."""
    return any(match[0][0] != '"' for match in _STRING_OR_CONSTANT.finditer(text))


def _joined(scope: Scope) -> dict[str, str]:
    """The request's headers as a ``Request`` holds them: a repeated one is the one
    value its copies make joined with ", "."""
    out: dict[str, str] = {}
    for raw_name, raw_value in scope["headers"]:
        name = raw_name.decode("latin-1").lower()
        value = raw_value.decode("latin-1")
        out[name] = f"{out[name]}, {value}" if name in out else value
    return out


def _refusal(refused: Refused) -> Response:
    headers = {"allow": "POST"} if refused.allow_post else None
    response = Response(refused.body, refused.status, headers=headers)
    response.headers["content-type"] = refused.content_type
    return response


def _with_headers(scope: Scope, values: dict[str, str]) -> Scope:
    """``scope`` reading ``values`` in place of its own headers of those names."""
    kept = [
        (name, value)
        for name, value in scope["headers"]
        if name.decode("latin-1").lower() not in values
    ]
    added = [
        (name.encode("latin-1"), value.encode("latin-1"))
        for name, value in values.items()
    ]
    return {**scope, "headers": [*kept, *added]}


class McpBodyTextMiddleware:
    """``/mcp``: TS's entry ladder in front of the transports, and the body read as
    the TS transport reads it, a lone surrogate carried to the tool and back as
    ``JSON.parse`` and ``JSON.stringify`` carry it.

    * A method other than POST is TS's 405 (``core.mcp_entry``).
    * The body is decoded as ``new TextDecoder()`` decodes it (the SDK's
      ``readRequestBody``): invalid UTF-8 and surrogate bytes are U+FFFD, one leading
      BOM is dropped.
    * ``core.mcp_entry.entry`` then answers what TS answers before a server sees the
      request (Content-Type, invalid JSON, the JSON-RPC shape, the envelope, the
      standard headers, Accept), or names the era, and the header values the Python
      transports read so they serve what TS serves. A modern answer carrying an
      error has TS's status for its code.
    * Each lone-surrogate escape becomes a ``SurrogateMarks`` mark, kept in the scope
      under ``SURROGATE_MARKS``: the 2025 transport's parser refuses the escape.
      ``RecordedTool`` gives its arguments the surrogates back and marks its answer's.
    * Each mark in the response is written as the escape ``JSON.stringify`` writes. An
      answer with a length is held until its body is whole, so the length is the new
      one; a stream's events are each one write, so a mark is never split.
    """

    def __init__(self, app: ASGIApp, path: str = "/mcp") -> None:
        self.app = app
        self.path = path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != self.path:
            await self.app(scope, receive, send)
            return
        if scope["method"] != "POST":
            outcome = entry(scope["method"], _joined(scope), "")
            if isinstance(outcome, Refused):
                await _refusal(outcome)(scope, receive, send)
                return
        chunks: list[bytes] = []
        while True:
            try:
                message = await receive()
            except BodyTooLargeError:
                # Read here, not in the transport: answer the limit's own 413.
                await too_large(scope)(scope, receive, send)
                return
            if message["type"] != "http.request":
                await self.app(scope, _replay([], message, receive), send)
                return
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        marks = SurrogateMarks()
        scope[SURROGATE_MARKS] = marks
        text = marks.carry(text_decoder_decode(body))
        outcome = entry("POST", _joined(scope), text)
        scope[MCP_ERA] = outcome.era
        if isinstance(outcome, Served):
            scope[MCP_CLIENT] = outcome.client
        if isinstance(outcome, Refused):
            await _refusal(outcome)(
                scope, _replay([], None, receive), _wired(marks, send)
            )
            return
        read = text.encode()
        values = dict(outcome.headers)
        if read != body:
            values["content-length"] = str(len(read))
        served = _with_headers(scope, values) if values else scope
        request: Message = {"type": "http.request", "body": read, "more_body": False}
        reply = _wired(marks, send)
        if outcome.era == "modern":
            reply = _modern_status(reply)
        await self.app(served, _replay([request], None, receive), reply)


def _modern_status(send: Send) -> Send:
    """A ``send`` giving a modern JSON answer that carries an error TS's status for
    its code (``mcp_entry.modern_status``): the Python transport answers an in-band
    error 400 where TS answers 200."""
    held: Message | None = None
    parts: list[bytes] = []

    async def sending(message: Message) -> None:
        nonlocal held
        if message["type"] == "http.response.start":
            media = MutableHeaders(scope=message).get("content-type", "")
            if media.startswith("application/json"):
                held = message
                return
            await send(message)
            return
        if held is None or message["type"] != "http.response.body":
            await send(message)
            return
        parts.append(message.get("body", b""))
        if message.get("more_body", False):
            return
        whole = b"".join(parts)
        start = held
        held = None
        try:
            answer = json.loads(whole)
        except ValueError:
            answer = None
        error = (
            cast(dict[str, Any], answer).get("error")
            if isinstance(answer, dict)
            else None
        )
        if isinstance(error, dict):
            code = cast(dict[str, Any], error).get("code")
            if isinstance(code, int):
                start = {**start, "status": modern_status(code)}
        await send(start)
        await send({**message, "body": whole})

    return sending


def _wired(marks: SurrogateMarks, send: Send) -> Send:
    """A ``send`` that writes each of ``marks``' marks as its JSON escape."""
    held: Message | None = None
    parts: list[bytes] = []

    async def wired(message: Message) -> None:
        nonlocal held
        if message["type"] == "http.response.start":
            if MutableHeaders(scope=message).get("content-length") is None:
                await send(message)
            else:
                held = message
            return
        if message["type"] != "http.response.body":
            await send(message)
            return
        if held is None:
            await send({**message, "body": marks.wire(message.get("body", b""))})
            return
        parts.append(message.get("body", b""))
        if message.get("more_body", False):
            return
        whole = marks.wire(b"".join(parts))
        MutableHeaders(scope=held)["content-length"] = str(len(whole))
        await send(held)
        held = None
        await send({**message, "body": whole})

    return wired


def _replay(first: list[Message], then: Message | None, receive: Receive) -> Receive:
    """A ``receive`` that hands out ``first``, then ``then``, then the real one."""
    queue = [*first, *([then] if then is not None else [])]

    async def replayed() -> Message:
        return queue.pop(0) if queue else await receive()

    return replayed


class UnhandledErrorMiddleware:
    """Answer an exception no route handled with the problem+json 500, inside the stack.

    Starlette's own catch-all (``ServerErrorMiddleware``) sits outside every wrapper in
    ``middleware_stack``, so what it sends carries neither the security headers nor
    ``Access-Control-Allow-Origin``: a browser then reports an opaque CORS failure
    instead of reading the problem. The TypeScript server's ``onError`` keeps both, and
    so does this: it is the innermost wrapper, so an answer it builds passes through
    CORS and the security headers on the way out. A response that has already started
    cannot be replaced, so that exception goes on to the server, which cuts the stream.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception:
            logger.exception(
                "[req] unhandled error on %s %s",
                scope["method"],
                redact_path_for_access_log(_raw_path(scope)),
            )
            if started:
                raise
            await problem_response(ApiError(Code.internal))(scope, receive, send)


class CorsMiddleware:
    """CORS exactly as ``apps/server`` answers it (Hono's ``cors()``, ``index.ts``).

    Starlette's own middleware differs from it in ways a client can see: it answers a
    preflight from an unknown origin ``400`` where Hono answers ``204`` without
    ``Access-Control-Allow-Origin`` (the browser then refuses the call), and it varies on
    four request headers. This one follows Hono:

    * the allowed origin is a loopback address or a name in ``ALLOWED_ORIGINS``;
    * every ``OPTIONS`` is answered here, ``204`` with no body, before routing;
    * the requested headers are reflected (the 2026-07-28 revision's ``Mcp-Param-*``
      family cannot be listed) and the methods and exposed headers are one comma list;
    * ``Vary: Origin`` goes on every answer, plus ``Access-Control-Request-Headers`` on a
      preflight that reflected some, as one header.

    No credentials are allowed, so reflecting headers adds no exposure.
    """

    def __init__(self, app: ASGIApp, allowed_origins: Sequence[str] = ()) -> None:
        self.app = app
        self.allowed_origins = frozenset(allowed_origins)

    def _allow_origin(self, origin: str) -> str | None:
        if not origin:
            return None
        if re.fullmatch(LOOPBACK_ORIGIN, origin) or origin in self.allowed_origins:
            return origin
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Headers(scope=scope)
        allow_origin = self._allow_origin(request.get("origin", ""))
        if scope["method"] == "OPTIONS":
            response = self._preflight(request, allow_origin)
            await response(scope, receive, send)
            return

        async def send_with_cors(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if allow_origin:
                    headers["Access-Control-Allow-Origin"] = allow_origin
                headers["Access-Control-Expose-Headers"] = ",".join(
                    CORS_EXPOSED_HEADERS
                )
                _vary(headers, "Origin")
            await send(message)

        await self.app(scope, receive, send_with_cors)

    @staticmethod
    def _preflight(request: Headers, allow_origin: str | None) -> Response:
        response = Response(status_code=204)
        headers = response.headers
        if allow_origin:
            headers["Access-Control-Allow-Origin"] = allow_origin
        headers["Access-Control-Expose-Headers"] = ",".join(CORS_EXPOSED_HEADERS)
        _vary(headers, "Origin")
        headers["Access-Control-Max-Age"] = str(CORS_MAX_AGE)
        headers["Access-Control-Allow-Methods"] = ",".join(CORS_METHODS)
        requested = request.get("access-control-request-headers", "")
        if requested:
            headers["Access-Control-Allow-Headers"] = ",".join(
                js_trim(name) for name in requested.split(",")
            )
            _vary(headers, "Access-Control-Request-Headers")
        return response


def _vary(headers: MutableHeaders, name: str) -> None:
    """Add ``name`` to the one ``Vary`` header, keeping what a route already put there."""
    present = [v.strip() for value in headers.getlist("vary") for v in value.split(",")]
    present = [v for v in present if v]
    if name.lower() not in (v.lower() for v in present):
        headers["Vary"] = ", ".join([*present, name])


class ShutdownGateMiddleware:
    """Refuse every request once the gate is set, before any route or auth.

    A health check that starts failing is how the platform learns to stop routing
    here, which is what draining wants. ``/mcp`` gets a JSON-RPC error a client can
    read; everything else the problem+json ``shutting_down``.
    """

    def __init__(self, app: ASGIApp, gate: ShutdownGate) -> None:
        self.app = app
        self.gate = gate

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self.gate.is_set:
            await self.app(scope, receive, send)
            return
        headers = {"Retry-After": "1"}
        if scope["path"] == "/mcp":
            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32000,
                        "message": "Server is shutting down, retry shortly",
                    },
                }
            ).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 503,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                        (b"retry-after", b"1"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        response = problem_response(ApiError(Code.shutting_down), headers)
        await response(scope, receive, send)


def middleware_stack(settings: Settings, gate: ShutdownGate) -> list[Middleware]:
    """The wrappers around the app, outermost first.

    Access log, security headers, body limit, CORS, shutdown gate, unhandled-error
    catch. The gate sits inside CORS so a refusal still carries the allow-origin
    header (a browser sees the 503, not an opaque CORS error) and inside the access
    log; the catch is innermost so a 500 carries every header the other answers do.
    """
    return [
        Middleware(AccessLogMiddleware),
        Middleware(SecurityHeadersMiddleware),
        Middleware(BodyLimitMiddleware),
        Middleware(CorsMiddleware, allowed_origins=settings.allowed_origins),
        Middleware(ShutdownGateMiddleware, gate=gate),
        Middleware(UnhandledErrorMiddleware),
    ]


__all__ = [
    "BODY_LIMIT_BYTES",
    "SURROGATE_MARKS",
    "AccessLogMiddleware",
    "BodyLimitMiddleware",
    "BodyTooLargeError",
    "CorsMiddleware",
    "McpBodyTextMiddleware",
    "SecurityHeadersMiddleware",
    "ShutdownGate",
    "ShutdownGateMiddleware",
    "UnhandledErrorMiddleware",
    "mask_ip",
    "middleware_stack",
    "redact_path_for_access_log",
]
