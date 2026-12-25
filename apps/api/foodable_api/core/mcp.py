"""FastMCP wiring: recorded tool schemas, a per-viewer ``tools/list``, hidden tools.

One ``FastMCP("Foodable")`` serves both protocol eras (``2026-07-28`` and
``2025-11-25``) from one stateless endpoint. The mechanism built here is what every
domain's ``tools.py`` uses:

* **Recorded schemas.** A zod schema and a pydantic schema describe the
  same arguments in different JSON. Each tool therefore advertises the input and output
  schema *recorded* from the TypeScript server, one per token kind (30 tools differ
  between the household token and a person's token), and the library's own additions
  (``_meta.fastmcp``) are left off. The arguments are validated by the tool's pydantic
  model, and the ``required`` list of the *viewer's* recorded schema is enforced on top
  of it: 30 tools require ``user_id`` for the household token and not for a
  person, so one model cannot tell them apart, and the viewer's kind reaches ``run``
  through ``_viewer_kind``, set by the call middleware.
* **Argument rules, as zod's ``z.object`` has them.** An unknown argument is
  ignored (a model must not set ``extra="forbid"``: ``create`` refuses it), so a call
  that works today still works. Types follow pydantic's default *lax* mode and not
  ``strict=True``: lax accepts every JSON value zod accepts (a whole float such as
  ``250.0`` for an integer, which strict mode refuses) and a few it refuses (``"250"``
  for an integer). Refusing a wrong type that zod refuses is not worth refusing a call
  that works today. The recorded refusals do not depend on it: none is a wrong type.
* **Per-viewer list.** One server instance, but ``tools/list`` is decided per
  request by middleware: a flag-gated tool is hidden from a viewer whose flag is off,
  ``_meta.ui`` is set only for a person with widgets on, and a hidden tool called by name
  is refused exactly like one that does not exist.

* **Tool errors read as the TypeScript server's did.** All text only, no
  ``structuredContent``: a refused argument is ``Input validation error: Invalid arguments
  for tool <name>: <path>: <message>``; a thrown ``ApiError`` and any unexpected
  exception are ``Error: <message>`` (never FastMCP's ``Error calling tool``); a result a
  handler returns itself (a guard refusal) is sent as it is. The message of an argument
  refusal is pydantic's where the recording has zod's, so the parity check compares the
  tool and the argument paths and not the wording (``tests/support/parity.py``).

Never use per-session state, elicitation or sampling from a tool: on a 2026-07-28
connection they are lost or raise, since the server keeps no session; a test scans for them.
"""

import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import mcp_types as mt
from fastmcp import FastMCP
from fastmcp.exceptions import NotFoundError
from fastmcp.resources.base import Resource, ResourceContent, ResourceResult
from fastmcp.resources.function_resource import FunctionResource
from fastmcp.server.dependencies import get_http_request
from fastmcp.server.low_level import LowLevelServer
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.server.middleware.middleware import CallNext
from fastmcp.tools import base as _fastmcp_tool_base
from fastmcp.tools.base import Tool, ToolResult
from mcp import MCPError
from pydantic import BaseModel, Field, PrivateAttr, ValidationError
from starlette.requests import Request

from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.config import Settings
from foodable_api.core.db import error_message
from foodable_api.core.errors import (
    ApiError,
    Code,
    pydantic_issues,
    to_tool_result,
    tool_error,
    unexpected_tool_result,
    validation_text,
)
from foodable_api.core.guard import ToolCaller
from foodable_api.core.http import SURROGATE_MARKS
from foodable_api.core.js_text import SurrogateMarks, has_lone_surrogate, to_usv
from foodable_api.core.mcp_entry import SUPPORTED_LEGACY_VERSIONS, zod_type
from foodable_api.core.mcp_instructions import SERVER_INSTRUCTIONS
from foodable_api.core.mcp_order import RESOURCE_ORDER, TOOL_ORDER
from foodable_api.core.mcp_widgets import WIDGET_RESOURCES, WidgetResource
from foodable_api.core.origin import base_url
from foodable_api.core.zod import coerces, non_finite_name
from foodable_api.version import repo_root, version

if TYPE_CHECKING:
    # Only an annotation: a domain's tools import this module while the registry
    # that lists them is still being imported.
    from foodable_api.registry import Domain

logger = logging.getLogger("foodable.mcp")

TokenKind = Literal["household", "user"]
TOKEN_KINDS: tuple[TokenKind, ...] = ("household", "user")


@dataclass(frozen=True, slots=True)
class McpViewer:
    """Who is asking, as far as ``tools/list`` is concerned.

    ``kind`` is the token kind (the household's bot token or a person's own); ``flags``
    the names of the flags that are on for them; ``widgets`` and ``goals`` whether the
    person has chat widgets on and has set goals (``_meta.ui`` depends on both);
    ``actor`` and ``client`` who calls, for ``current_caller``.
    """

    kind: TokenKind
    flags: frozenset[str] = frozenset()
    widgets: bool = False
    goals: bool = False
    # Who calls: the bearer's actor and the OAuth app its token was issued to. None
    # for no token or one that names nobody; a tool that needs a caller refuses it.
    actor: UserActor | HouseholdActor | None = None
    client: str | None = None


# The viewer when no resolver says otherwise (the app resolves the bearer
# token): a person's token kind, no flag on, no widgets, so nothing gated or
# widget-only is ever revealed by default.
ANONYMOUS = McpViewer(kind="user")

type ViewerResolver = Callable[[Request], Awaitable[McpViewer]]

# The token kind of the call being served, for ``RecordedTool.run`` (which FastMCP calls
# with the arguments alone). Set by ``ViewerToolsMiddleware.on_call_tool`` around the
# call, per task, so concurrent calls of different kinds never see each other's.
_viewer_kind: ContextVar[TokenKind] = ContextVar(
    "foodable_mcp_viewer_kind", default="user"
)


# The whole viewer of the call being served, for ``current_caller``; set beside
# ``_viewer_kind``.
_call_viewer: ContextVar[McpViewer] = ContextVar(
    "foodable_mcp_call_viewer", default=ANONYMOUS
)


class _ToolCall:
    """One tool call's handler run: ``open`` while the handler runs and no longer."""

    __slots__ = ("open",)

    def __init__(self) -> None:
        self.open = True


# The handler run being served, set by ``RecordedTool._answer`` around the handler
# alone, so a resource read, the middleware's own work and a REST request never see
# it. A task a handler starts copies this context and so holds the run too: the run
# is closed when the handler returns, and ``in_tool_call`` reads that, so work that
# outlives the call is not part of it.
_tool_call: ContextVar[_ToolCall | None] = ContextVar(
    "foodable_mcp_tool_call", default=None
)


def in_tool_call() -> bool:
    """Whether an MCP tool's handler is running now, for a person's token and the
    household's alike. A row a handler writes is the agent's work: this is how an
    insert knows to mark it (``ai_made``)."""
    run = _tool_call.get()
    return run is not None and run.open


def current_caller() -> ToolCaller:
    """Who called the tool being run: the bearer's actor and OAuth app.

    Raises ``unauthenticated`` when the call has none, so no handler ever acts for
    nobody. Behind the ``/mcp`` gate (``McpAuthGate``) a caller without a bearer has
    had its 401 already; this covers an app built with a test viewer, which has no
    gate.
    """
    viewer = _call_viewer.get()
    if viewer.actor is None:
        raise ApiError(Code.unauthenticated)
    return ToolCaller(viewer.actor, viewer.client)


async def anonymous_viewer(_: Request) -> McpViewer:
    return ANONYMOUS


@dataclass(frozen=True, slots=True)
class RecordedSchemas:
    """The input and output JSON schema the TypeScript server advertised, verbatim."""

    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None


type ToolHandler[A: BaseModel] = Callable[[A], Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """What the TypeScript server advertised for one tool: its title, description,
    annotations, ``_meta`` and the schemas per token kind, kept in the domain's
    ``schemas.py`` (the api image ships no test goldens). The parity list check
    (``tests/parity/test_parity.py``) holds each one to the recording."""

    name: str
    title: str
    description: str
    annotations: dict[str, Any] | None
    recorded: Mapping[TokenKind, RecordedSchemas]
    meta: dict[str, Any] | None = None

    def tool[A: BaseModel](
        self,
        arguments: type[A],
        handler: ToolHandler[A],
        *,
        gate: str | None = None,
        widget_meta: dict[str, Any] | None = None,
        widget_needs_goals: bool = False,
    ) -> RecordedTool:
        return RecordedTool.create(
            name=self.name,
            title=self.title,
            description=self.description,
            annotations=self.annotations,
            recorded=self.recorded,
            arguments=arguments,
            handler=handler,
            gate=gate,
            meta=self.meta,
            widget_meta=widget_meta,
            widget_needs_goals=widget_needs_goals,
        )


def tool_spec(
    name: str,
    *,
    title: str,
    description: str,
    annotations: dict[str, Any] | None,
    household: Mapping[str, Any],
    user: Mapping[str, Any],
    meta: dict[str, Any] | None = None,
) -> ToolSpec:
    """A ``ToolSpec`` from the recorded ``{"inputSchema", "outputSchema"}`` of each
    token kind (``tool_schemas.json``'s shape)."""
    return ToolSpec(
        name=name,
        title=title,
        description=description,
        annotations=annotations,
        recorded={
            "household": RecordedSchemas(
                input_schema=dict(household["inputSchema"]),
                output_schema=household["outputSchema"],
            ),
            "user": RecordedSchemas(
                input_schema=dict(user["inputSchema"]),
                output_schema=user["outputSchema"],
            ),
        },
        meta=meta,
    )


def load_tool_schemas(path: Path) -> dict[str, dict[TokenKind, RecordedSchemas]]:
    """Read a ``tool_schemas.json`` (the recording's format): tool name -> schemas per token kind."""
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        name: {
            kind: RecordedSchemas(
                input_schema=per_kind[kind]["inputSchema"],
                output_schema=per_kind[kind]["outputSchema"],
            )
            for kind in TOKEN_KINDS
        }
        for name, per_kind in data["tools"].items()
    }


class RecordedTool(Tool):
    """A tool that advertises recorded schemas and ``_meta``, chosen per viewer."""

    gate: str | None = Field(default=None, exclude=True)
    recorded: Mapping[TokenKind, RecordedSchemas] = Field(exclude=True)
    widget_meta: dict[str, Any] | None = Field(default=None, exclude=True)
    widget_needs_goals: bool = Field(default=False, exclude=True)

    _arguments: type[BaseModel] = PrivateAttr()
    _handler: ToolHandler[Any] = PrivateAttr()

    @classmethod
    def create[A: BaseModel](
        cls,
        *,
        name: str,
        title: str,
        description: str,
        annotations: dict[str, Any] | None,
        recorded: Mapping[TokenKind, RecordedSchemas],
        arguments: type[A],
        handler: ToolHandler[A],
        gate: str | None = None,
        meta: dict[str, Any] | None = None,
        widget_meta: dict[str, Any] | None = None,
        widget_needs_goals: bool = False,
    ) -> RecordedTool:
        """``gate`` is a flag name; ``meta`` is always sent; ``widget_meta`` (the
        ``_meta.ui`` keys) only to a person with widgets on, and with goals too when
        ``widget_needs_goals``."""
        if arguments.model_config.get("extra") == "forbid":
            raise ValueError(
                f"{name}: the arguments model sets extra='forbid', but the TypeScript "
                "server ignores unknown arguments (zod's z.object). Leave extra at its "
                "default so a call that works today still works."
            )
        default = recorded["user"]
        tool = cls(
            name=name,
            title=title,
            description=description,
            annotations=mt.ToolAnnotations(**annotations) if annotations else None,
            parameters=default.input_schema,
            output_schema=default.output_schema,
            meta=meta,
            gate=gate,
            recorded=recorded,
            widget_meta=widget_meta,
            widget_needs_goals=widget_needs_goals,
        )
        tool._arguments = arguments
        tool._handler = handler
        return tool

    def visible_to(self, viewer: McpViewer) -> bool:
        return self.gate is None or self.gate in viewer.flags

    def for_viewer(self, viewer: McpViewer) -> RecordedTool:
        """A copy carrying the schemas of the viewer's token kind and its ``_meta``."""
        schemas = self.recorded[viewer.kind]
        meta = dict(self.meta) if self.meta else {}
        widgets_on = viewer.widgets and (viewer.goals or not self.widget_needs_goals)
        if widgets_on and self.widget_meta:
            meta.update(self.widget_meta)
        return self.model_copy(
            update={
                "parameters": schemas.input_schema,
                "output_schema": schemas.output_schema,
                "meta": meta or None,
            }
        )

    def get_meta(self) -> dict[str, Any]:
        """``_meta`` exactly as recorded: FastMCP's own ``fastmcp`` key is not added."""
        return dict(self.meta) if self.meta else {}

    def to_mcp_tool(self, **overrides: Any) -> mt.Tool:
        return super().to_mcp_tool(**{**overrides, "_meta": self.get_meta() or None})

    def refusal(
        self, arguments: dict[str, Any], kind: TokenKind
    ) -> tuple[BaseModel | None, list[tuple[str, str]]]:
        """The parsed arguments, or the issues that refuse them, for a ``kind`` of viewer.

        The model judges the values; the recorded schema of ``kind`` adds the arguments
        it requires that the model leaves optional (``user_id`` for the household token).
        Issues come in the recorded schema's argument order, as zod reports them.
        """
        issues: list[tuple[str, str]] = []
        parsed: BaseModel | None = None
        try:
            parsed = self._arguments.model_validate(arguments)
        except ValidationError as error:
            issues = pydantic_issues(error)
        schema = self.recorded[kind].input_schema
        properties = cast("Mapping[str, Any]", schema.get("properties") or {})
        reported = {path.split(".")[0] for path, _ in issues}
        # A ``z.coerce`` argument reads a JSON null as a value (``Number(null)`` is 0),
        # which the model has judged already.
        coerced = {
            field.alias or key
            for key, field in self._arguments.model_fields.items()
            if coerces(field.metadata)
        }
        for name in cast("Sequence[str]", schema.get("required") or ()):
            if name in reported or (name in coerced and name in arguments):
                continue
            message = _missing_message(properties.get(name), arguments, name)
            if message is not None:
                issues.append((name, message))
        if not issues:
            return parsed, []
        order = {name: place for place, name in enumerate(properties)}
        issues.sort(key=lambda issue: order.get(issue[0].split(".")[0], len(order)))
        return None, issues

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        # The arguments as JSON.parse reads them, lone surrogates and all; the answer
        # as JSON.stringify writes it (``core/http.McpBodyTextMiddleware``).
        marks = _request_marks()
        if marks is not None:
            arguments = marks.restore(arguments)
        return SentAsRecorded.of(await self._answer(arguments, marks), marks)

    async def _answer(
        self, arguments: dict[str, Any], marks: SurrogateMarks | None
    ) -> ToolResult:
        parsed, issues = self.refusal(arguments, _viewer_kind.get())
        if parsed is None:
            return tool_error(validation_text(self.name, issues))
        try:
            kept = _KEEP_NON_FINITE.set(True)
            call = _ToolCall()
            running = _tool_call.set(call)
            try:
                answer = await self._handler(parsed)
            finally:
                call.open = False
                _tool_call.reset(running)
                _KEEP_NON_FINITE.reset(kept)
            if (unfit := self._unfit_output(answer)) is not None:
                return unfit
            if isinstance(answer, ToolResult) and _non_finite_numbers(
                answer.structured_content, ()
            ):
                # No output check to fail (no outputSchema, or an error answer):
                # FastMCP's own refusal, as before.
                answer = ToolResult(
                    content=answer.content,
                    structured_content=answer.structured_content,
                    meta=answer.meta,
                    is_error=answer.is_error,
                )
            # A plain answer is serialized here, so its surrogates are marked first.
            return self.convert_result(_sendable(answer, marks))
        except ApiError as error:
            return to_tool_result(error)
        except Exception as error:
            # Never FastMCP's "Error calling tool '<name>': ...": the same text a thrown
            # error has, and the traceback to the log (the agent gets the message only).
            logger.exception("[mcp] %s raised an unexpected error", self.name)
            return unexpected_tool_result(error)

    def _unfit_output(self, answer: object) -> ToolResult | None:
        """The SDK's output check, for the one way a ported answer can fail it: a
        number its ``z.number()`` refuses (NaN or an infinity, which JSON cannot
        carry). The call is then an error with the SDK's words."""
        if self.recorded[_viewer_kind.get()].output_schema is None:
            return None
        if isinstance(answer, ToolResult):
            if answer.is_error:
                return None
            answer = answer.structured_content
        issues = [
            f"{path}: Invalid input: expected number, received {name}" if path
            else f"Invalid input: expected number, received {name}"
            for path, name in _non_finite_numbers(answer, ())
        ]  # fmt: skip
        if not issues:
            return None
        return tool_error(
            f"Output validation error: Invalid structured content for tool "
            f"{self.name}: {', '.join(issues)}"
        )


_KEEP_NON_FINITE: ContextVar[bool] = ContextVar("keep_non_finite", default=False)
_fastmcp_reject_nonfinite = _fastmcp_tool_base._reject_nonfinite  # pyright: ignore[reportPrivateUsage]


def _reject_nonfinite_outside_handlers(value: Any, path: str = "$") -> None:
    """FastMCP refuses a NaN or an infinity as a ``ToolResult`` is built, which is
    inside a tool's handler, so its words would answer. While a ``RecordedTool``
    handler runs the number is kept instead, and ``RecordedTool`` refuses it after
    the handler has answered, as the SDK's output check does, whichever way the
    tool built its result."""
    if not _KEEP_NON_FINITE.get():
        _fastmcp_reject_nonfinite(value, path)


_fastmcp_tool_base._reject_nonfinite = _reject_nonfinite_outside_handlers  # pyright: ignore[reportPrivateUsage]


def text_result(text: str, structured: object = None) -> ToolResult:
    """A text answer with its ``structuredContent``. One holding a NaN or an
    infinity is kept as it is (FastMCP's ``ToolResult`` refuses it as it is built,
    inside the handler) so that ``RecordedTool`` refuses it as the SDK's output
    check does, after the handler has answered."""
    content = [mt.TextContent(type="text", text=text)]
    if _non_finite_numbers(structured, ()):
        return ToolResult.model_construct(
            content=content, structured_content=structured, meta=None, is_error=False
        )
    return ToolResult(content=content, structured_content=structured)


def _non_finite_numbers(value: object, at: tuple[str, ...]) -> list[tuple[str, str]]:
    """``(path, zod's name for it)`` of each NaN or infinity in ``value``."""
    if isinstance(value, float):
        name = non_finite_name(value)
        return [] if name is None else [(".".join(at), name)]
    if isinstance(value, Mapping):
        items = cast("Mapping[object, object]", value).items()
        return [
            found for k, v in items for found in _non_finite_numbers(v, (*at, str(k)))
        ]
    if isinstance(value, list | tuple):
        listed = cast("Sequence[object]", value)
        return [
            found
            for i, v in enumerate(listed)
            for found in _non_finite_numbers(v, (*at, str(i)))
        ]
    return []


class _WireResult(mt.CallToolResult):
    """A ``tools/call`` result that carries ``isError`` only when it is true."""

    is_error: bool | None = None  # pyright: ignore[reportIncompatibleVariableOverride]


class SentAsRecorded(ToolResult):
    """A tool's result on the wire as the TypeScript SDK sends it: ``isError`` only
    on an error (the SDK leaves it out of a success, FastMCP writes ``false``), so a
    client that compares results byte for byte sees no difference (the recorded goldens)."""

    @classmethod
    def of(
        cls, result: ToolResult, marks: SurrogateMarks | None = None
    ) -> SentAsRecorded:
        return cls(
            content=[
                item.model_copy(update={"text": _sendable(item.text, marks)})
                if isinstance(item, mt.TextContent)
                else item
                for item in result.content
            ],
            structured_content=_sendable(result.structured_content, marks),
            meta=result.meta,
            is_error=result.is_error,
        )

    def to_mcp_result(self) -> mt.CallToolResult:
        return _WireResult(
            content=self.content,
            structured_content=self.structured_content,
            is_error=True if self.is_error else None,
            _meta=self.meta,  # pyright: ignore[reportCallIssue]
        )


def _request_marks() -> SurrogateMarks | None:
    """The current /mcp request's ``SurrogateMarks``, if a request is being served."""
    try:
        request = get_http_request()
    except RuntimeError:
        return None
    marks = request.scope.get(SURROGATE_MARKS)
    return marks if isinstance(marks, SurrogateMarks) else None


def _sendable[V](value: V, marks: SurrogateMarks | None) -> V:
    """``value`` with each lone surrogate marked for the wire, where the response
    writes it as its escape; with no request to write it, as U+FFFD (JSON
    serialization cannot write the character)."""
    if marks is not None:
        return marks.hide(value)
    if isinstance(value, str) and has_lone_surrogate(value):
        return cast("V", to_usv(value))
    return value


_ABSENT = object()


def _missing_message(
    schema: Any, arguments: Mapping[str, Any], name: str
) -> str | None:
    """Why a required argument is refused as given, in zod's words, or ``None``.

    Absent is ``expected string, received undefined``; a JSON ``null`` is ``received
    null`` unless the recorded schema of the argument allows null.
    """
    value = arguments.get(name, _ABSENT)
    if value is not _ABSENT and (value is not None or _allows_null(schema)):
        return None
    received = "undefined" if value is _ABSENT else "null"
    kind = (
        cast("Mapping[str, Any]", schema).get("type")
        if isinstance(schema, dict)
        else None
    )
    if not isinstance(kind, str):
        return "Invalid input"
    return f"Invalid input: expected {_ZOD_TYPES.get(kind, kind)}, received {received}"


# zod names a number "number" whether or not it must be whole.
_ZOD_TYPES = {"integer": "number"}


def _allows_null(schema: Any) -> bool:
    """Whether a recorded JSON schema lets ``null`` through (``anyOf`` with a null...)."""
    if not isinstance(schema, dict):
        return True
    node = cast("Mapping[str, Any]", schema)
    kind = node.get("type")
    if kind == "null" or (isinstance(kind, list) and "null" in kind):
        return True
    if "const" in node and node["const"] is None:
        return True
    if None in cast("Sequence[Any]", node.get("enum") or ()):
        return True
    return any(
        _allows_null(branch)
        for key in ("anyOf", "oneOf")
        for branch in cast("Sequence[Any]", node.get(key) or ())
    )


def tool_not_found(name: str) -> MCPError:
    """The JSON-RPC error the TypeScript server answers for a tool it does not list.

    The TS server answered it for a flag-gated tool called with its flag off: ``-32602`` with
    ``Tool <name> not found``, an error and not a ``tools/call`` result. A hidden tool and
    an unknown name get this one answer, in both eras.
    """
    return MCPError(code=mt.INVALID_PARAMS, message=f"Tool {name} not found")


type ResourceReader = Callable[[], Awaitable[str]]


class RecordedResource(FunctionResource):
    """A resource listed as recorded: FastMCP's own ``_meta.fastmcp`` is not added."""

    def get_meta(self) -> dict[str, Any]:
        return dict(self.meta) if self.meta else {}

    def to_mcp_resource(self, **overrides: Any) -> mt.Resource:
        return super().to_mcp_resource(
            **{**overrides, "_meta": self.get_meta() or None}
        )


def text_resource(
    mcp: FastMCP,
    uri: str,
    *,
    name: str,
    title: str,
    description: str,
    read: ResourceReader,
) -> None:
    """A ``text/plain`` resource read for the caller (``current_caller`` works in
    ``read``). Anything ``read`` raises is the JSON-RPC error the TS server sent for
    a throwing resource callback: ``-32603`` with the error's own message."""

    async def handler() -> str:
        try:
            return await read()
        except MCPError:
            raise
        except Exception as error:
            message = (
                str(error) if isinstance(error, ApiError) else error_message(error)
            )
            raise MCPError(code=mt.INTERNAL_ERROR, message=message) from error

    mcp.add_resource(
        RecordedResource.from_function(
            handler,
            uri,
            name=name,
            title=title,
            description=description,
            mime_type="text/plain",
        )
    )


# The MCP Apps resource type, and what TS sends beside each widget's text.
MCP_APP_MIME_TYPE = "text/html;profile=mcp-app"
_WIDGET_CONTENT_META: dict[str, Any] = {"ui": {"prefersBorder": True}}
WIDGETS_DIST = repo_root() / "packages" / "widgets" / "dist"


def widget_resource(mcp: FastMCP, widget: WidgetResource, dist: Path) -> None:
    """``widget`` as TS's ``registerWidgetResource`` serves it: the built file's
    text, with ``_meta.ui.prefersBorder``. The file is read on first use, so a
    server whose widgets were never built still starts; its read is then the
    -32603 a throwing resource callback gets."""
    path = dist / widget.file
    held: list[str] = []

    async def handler() -> ResourceResult:
        if not held:
            try:
                held.append(path.read_text("utf-8"))
            except OSError as error:
                logger.error("widget %s is not built: %s", widget.file, error)
                raise MCPError(
                    code=mt.INTERNAL_ERROR,
                    message=f"widget {widget.file} is not built",
                ) from error
        return ResourceResult(
            [
                ResourceContent(
                    held[0], mime_type=MCP_APP_MIME_TYPE, meta=_WIDGET_CONTENT_META
                )
            ]
        )

    mcp.add_resource(
        RecordedResource.from_function(
            handler,
            widget.uri,
            name=widget.name,
            title=widget.title,
            description=widget.description,
            mime_type=MCP_APP_MIME_TYPE,
        )
    )


def _in_order[T](
    items: Sequence[T], key: Callable[[T], str], order: Sequence[str]
) -> list[T]:
    """``items`` in ``order`` (TS's registration order); any it does not name after
    them, as they came."""
    rank = {name: at for at, name in enumerate(order)}
    return sorted(items, key=lambda item: rank.get(key(item), len(rank)))


class ViewerToolsMiddleware(Middleware):
    """Decide ``tools/list`` and ``tools/call`` per request, from the viewer, and
    name the caller of a ``resources/read``."""

    def __init__(self, resolve: ViewerResolver) -> None:
        self._resolve = resolve

    async def _viewer(self) -> McpViewer:
        try:
            request = get_http_request()
        except RuntimeError:
            return ANONYMOUS
        return await self._resolve(request)

    async def on_list_tools(
        self,
        context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        tools = await call_next(context)
        viewer = await self._viewer()
        shown: list[Tool] = []
        for tool in tools:
            if not isinstance(tool, RecordedTool):
                shown.append(tool)
            elif tool.visible_to(viewer):
                shown.append(tool.for_viewer(viewer))
        return _in_order(shown, lambda tool: tool.name, TOOL_ORDER)

    async def on_list_resources(
        self,
        context: MiddlewareContext[mt.ListResourcesRequest],
        call_next: CallNext[mt.ListResourcesRequest, Sequence[Resource]],
    ) -> Sequence[Resource]:
        resources = await call_next(context)
        return _in_order(resources, lambda r: str(r.uri), RESOURCE_ORDER)

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        fastmcp_context = context.fastmcp_context
        if fastmcp_context is None:
            return await call_next(context)
        name = context.message.name
        tool = await fastmcp_context.fastmcp.get_tool(name)
        if tool is None:
            raise tool_not_found(name)
        viewer = await self._viewer()
        if isinstance(tool, RecordedTool) and not tool.visible_to(viewer):
            # A hidden tool is refused exactly like a name nobody ever registered.
            raise tool_not_found(name)
        token = _viewer_kind.set(viewer.kind)
        whole = _call_viewer.set(viewer)
        try:
            return await call_next(context)
        finally:
            _call_viewer.reset(whole)
            _viewer_kind.reset(token)

    async def on_read_resource(
        self,
        context: MiddlewareContext[mt.ReadResourceRequestParams],
        call_next: CallNext[mt.ReadResourceRequestParams, ResourceResult],
    ) -> ResourceResult:
        viewer = await self._viewer()
        token = _viewer_kind.set(viewer.kind)
        whole = _call_viewer.set(viewer)
        try:
            return await call_next(context)
        except NotFoundError as error:
            # TS's wording: the URI as it is, not its repr.
            uri = str(context.message.uri)
            raise MCPError(
                code=mt.INVALID_PARAMS,
                message=f"Resource not found: {uri}",
                data={"uri": uri},
            ) from error
        finally:
            _call_viewer.reset(whole)
            _viewer_kind.reset(token)


# What TS's server answers with, whatever FastMCP and the SDK would add: no prompts,
# logging, completions, subscriptions or extensions, and lists that never change.
CAPABILITIES = mt.ServerCapabilities(
    tools=mt.ToolsCapability(list_changed=False),
    resources=mt.ResourcesCapability(list_changed=False),
)
# Methods the SDK and FastMCP serve and TS does not: TS answers each "Method not
# found".
_UNSERVED_METHODS = (
    "prompts/list",
    "prompts/get",
    "logging/setLevel",
    "completion/complete",
)


def server_icons(origin: str) -> list[mt.Icon]:
    """``newMcpServer``'s three icons, under ``origin``."""
    return [
        mt.Icon(src=f"{origin}/favicon.ico", mime_type="image/x-icon"),
        mt.Icon(
            src=f"{origin}/brand/icon-light.svg",
            mime_type="image/svg+xml",
            sizes=["any"],
            theme="light",
        ),
        mt.Icon(
            src=f"{origin}/brand/icon-dark.svg",
            mime_type="image/svg+xml",
            sizes=["any"],
            theme="dark",
        ),
    ]


class _FoodableServer(LowLevelServer[Any]):
    """FastMCP's low-level server, with TS's identity: icons under the origin of the
    request being served (TS builds a server per request, under its base URL), the
    ``serverInfo`` stamp built per request for the same reason, and TS's
    capabilities. Put on the instance FastMCP built (``_identify``)."""

    foodable_settings: Settings

    @property
    def icons(self) -> list[mt.Icon] | None:  # type: ignore[override]
        try:
            request = get_http_request()
        except RuntimeError:
            return None
        return server_icons(base_url(request, self.foodable_settings))

    @icons.setter
    def icons(self, _: list[mt.Icon] | None) -> None:
        """The icons are the request's; what FastMCP sets is not kept."""

    @property
    def server_info_stamp(self) -> dict[str, Any]:  # type: ignore[override]
        return self.server_info.model_dump(
            by_alias=True, mode="json", exclude_none=True
        )

    def get_capabilities(self, *_: Any, **__: Any) -> mt.ServerCapabilities:  # type: ignore[override]
        return CAPABILITIES.model_copy(deep=True)


class _TsMethodNotFound:
    """The SDK's "Method not found" carries the method as ``data``; TS's does not."""

    async def __call__(
        self, ctx: Any, call_next: Callable[[Any], Awaitable[Any]]
    ) -> Any:
        try:
            return await call_next(ctx)
        except MCPError as error:
            if error.code != mt.METHOD_NOT_FOUND or error.data is None:
                raise
            raise MCPError(code=mt.METHOD_NOT_FOUND, message=error.message) from None


class _TsHandshakeRevision:
    """TS's handshake answers with the revision the client asked for when TS serves
    it, 2024-10-07 included, which the Python SDK does not know (it answers its
    latest). Any other request is left alone."""

    async def __call__(
        self, ctx: Any, call_next: Callable[[Any], Awaitable[Any]]
    ) -> Any:
        result = await call_next(ctx)
        params = ctx.params
        if ctx.method != "initialize" or not isinstance(params, Mapping):
            return result
        asked = cast(Mapping[str, Any], params).get("protocolVersion")
        if asked in SUPPORTED_LEGACY_VERSIONS and isinstance(result, dict):
            return {**cast(dict[str, Any], result), "protocolVersion": asked}
        return result


class _TsCallParams:
    """TS's request schema, where the Python SDK is more lenient: ``tools/call``'s
    ``arguments`` must be a record when it is sent (``null`` or a list is refused,
    before any tool runs; the SDK takes ``null`` as no arguments), and a list's
    ``cursor`` must be a string when it is sent. The refusals are TS's: -32602 with
    Zod's issue list for ``arguments``, -32603 with the bare issue list for
    ``cursor``."""

    async def __call__(
        self, ctx: Any, call_next: Callable[[Any], Awaitable[Any]]
    ) -> Any:
        params = ctx.params
        if not isinstance(params, Mapping):
            return await call_next(ctx)
        given = cast(Mapping[str, Any], params)
        if (
            ctx.method == "tools/call"
            and isinstance(given.get("name"), str)
            and "arguments" in given
        ):
            received = zod_type(given["arguments"])
            if received != "object":
                raise MCPError(
                    code=mt.INVALID_PARAMS,
                    message="Invalid tools/call request: "
                    + _zod_issues("record", "arguments", received),
                )
        if ctx.method in _PAGED_METHODS and "cursor" in given:
            received = zod_type(given["cursor"])
            if received != "string":
                raise MCPError(
                    code=mt.INTERNAL_ERROR,
                    message=_zod_issues("string", "cursor", received),
                )
        return await call_next(ctx)


# The list methods whose params carry a ``cursor``.
_PAGED_METHODS = frozenset({"tools/list", "resources/list", "resources/templates/list"})


def _zod_issues(expected: str, key: str, received: str) -> str:
    """Zod's one ``invalid_type`` issue at ``params.<key>``, as TS prints the list."""
    issues = [
        {
            "expected": expected,
            "code": "invalid_type",
            "path": ["params", key],
            "message": f"Invalid input: expected {expected}, received {received}",
        }
    ]
    return json.dumps(issues, indent=2, ensure_ascii=False)


def _identify(mcp: FastMCP, settings: Settings) -> None:
    """Give ``mcp`` TS's identity, capabilities and method set."""
    server = mcp._mcp_server  # pyright: ignore[reportPrivateUsage]
    server.__class__ = _FoodableServer
    cast(_FoodableServer, server).foodable_settings = settings
    server.title = "Foodable"
    server.instructions = SERVER_INSTRUCTIONS
    for method in _UNSERVED_METHODS:
        server._request_handlers.pop(method, None)  # pyright: ignore[reportPrivateUsage]
    server.middleware.insert(0, _TsMethodNotFound())
    server.middleware.append(_TsHandshakeRevision())
    server.middleware.append(_TsCallParams())


def build_mcp(
    domains: Sequence[Domain],
    resolve_viewer: ViewerResolver | None,
    settings: Settings,
    widgets_dist: Path = WIDGETS_DIST,
) -> FastMCP:
    """The one server: every domain's tools and resources and the chat widgets
    (read from ``widgets_dist``), behind the per-viewer middleware, with TS's
    identity under each request's origin (``settings`` pins it)."""
    mcp = FastMCP(
        "Foodable",
        version=version(),
        instructions=SERVER_INSTRUCTIONS,
        # Keep the recorded schemas as recorded: no $ref inlining.
        dereference_schemas=False,
    )
    _identify(mcp, settings)
    mcp.add_middleware(ViewerToolsMiddleware(resolve_viewer or anonymous_viewer))
    for widget in WIDGET_RESOURCES:
        widget_resource(mcp, widget, widgets_dist)
    for domain in domains:
        if domain.register_tools is not None:
            domain.register_tools(mcp)
    return mcp
