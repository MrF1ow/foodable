"""One registry of error codes and one problem+json shape, used everywhere.

A service raises ``ApiError(Code.x, detail)``. The FastAPI handler turns it into an
RFC 9457 ``application/problem+json`` body; an MCP tool turns the same error into an
``isError`` result with ``to_tool_result``. A domain never builds an error response by
hand, and a new error is one ``Code`` entry plus one ``CODES`` row.
"""

import logging
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, cast

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from fastmcp.tools.base import ToolResult
from mcp_types import TextContent
from psycopg import errors as pg_errors
from pydantic import BaseModel, ConfigDict
from pydantic import ValidationError as PydanticValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from foodable_api.core.db import DatabaseError, error_message
from foodable_api.core.log_paths import redact_path_for_access_log

logger = logging.getLogger("foodable.errors")

PROBLEM_JSON = "application/problem+json"
TYPE_PREFIX = "urn:foodable:error:"


class Code(StrEnum):
    """Every error the api can report. Codes are snake_case; the value is the name."""

    invalid_input = "invalid_input"
    bad_request = "bad_request"
    unauthenticated = "unauthenticated"
    forbidden = "forbidden"
    not_found = "not_found"
    method_not_allowed = "method_not_allowed"
    conflict = "conflict"
    payload_too_large = "payload_too_large"
    unsupported_media_type = "unsupported_media_type"
    rate_limited = "rate_limited"
    shutting_down = "shutting_down"
    not_ready = "not_ready"
    internal = "internal"
    # Sign-in, sign-up and the viewer. The web names these in
    # /login?error=<code> and maps no_household to its create-household page.
    invalid_credentials = "invalid_credentials"
    sign_in_unavailable = "sign_in_unavailable"
    invite_required = "invite_required"
    invalid_invite = "invalid_invite"
    signup_closed = "signup_closed"
    weak_password = "weak_password"  # noqa: S105 - an error code
    invalid_email = "invalid_email"
    email_taken = "email_taken"
    login_session_expired = "login_session_expired"
    no_household = "no_household"
    unknown_flag = "unknown_flag"
    # Creating a household: the viewer has one, or the deploy has its one.
    already_in_household = "already_in_household"
    household_exists = "household_exists"
    # A lookup the server makes on the viewer's behalf (Open Food Facts) failed: the
    # web shows it as "lookup failed" with ``detail``, as it does today.
    lookup_failed = "lookup_failed"
    # A write names a food that lacks calories, protein, carbs or fat (``missing``
    # lists them, ``food_id`` names the row that is short), or would take the last
    # numbers a food or its products have.
    needs_macros = "needs_macros"
    # A food a quick log made is filed as a product or made a usual product: its
    # numbers are for one serving, so the plain food would read them as 100 g.
    quick_logged_food = "quick_logged_food"
    # A meal's totals are the sum of its items (``meal_totals_from_items``), a meal
    # with no items is locked (``meal_locked``) and an item meal keeps at least one
    # item (``meal_needs_item``). All three wait for ``strict-macros``.
    meal_totals_from_items = "meal_totals_from_items"
    meal_locked = "meal_locked"
    meal_needs_item = "meal_needs_item"
    last_product_numbers = "last_product_numbers"
    last_numbers = "last_numbers"
    # Switching ``strict-macros`` on while foods are missing calories, protein, carbs
    # or fat; both carry ``count`` and the first ``names``. Before the ingredient
    # match has run it is ``numbers_not_ready`` instead, because the match may fill
    # in plain foods (never products); the owner can wait for it or give each food
    # its numbers.
    foods_without_numbers = "foods_without_numbers"
    numbers_not_ready = "numbers_not_ready"
    # Setting a food's ingredient: the id is not an entry of the ingredient list the
    # household has loaded, or the food is a supply or a product (filed under another
    # food) and has no ingredient to set. A quick log's food, a branded one and a
    # scanned one are plain foods here: only the match by name skips them.
    unknown_concept = "unknown_concept"
    not_a_plain_food = "not_a_plain_food"


@dataclass(frozen=True, slots=True)
class ErrorSpec:
    status: int
    title: str


CODES: dict[Code, ErrorSpec] = {
    Code.invalid_input: ErrorSpec(422, "The request is not valid"),
    Code.bad_request: ErrorSpec(400, "The request could not be understood"),
    Code.unauthenticated: ErrorSpec(401, "Sign in required"),
    Code.forbidden: ErrorSpec(403, "Not allowed"),
    Code.not_found: ErrorSpec(404, "Not found"),
    Code.method_not_allowed: ErrorSpec(405, "Method not allowed"),
    Code.conflict: ErrorSpec(409, "The request conflicts with the current state"),
    Code.payload_too_large: ErrorSpec(413, "The request body is too large"),
    Code.unsupported_media_type: ErrorSpec(415, "That content type is not supported"),
    Code.rate_limited: ErrorSpec(429, "Too many requests, retry shortly"),
    Code.shutting_down: ErrorSpec(503, "The server is shutting down, retry shortly"),
    Code.not_ready: ErrorSpec(503, "The server is not ready"),
    Code.internal: ErrorSpec(500, "Something went wrong on the server"),
    Code.invalid_credentials: ErrorSpec(401, "Wrong email, username or password"),
    Code.sign_in_unavailable: ErrorSpec(
        503, "Signing in is unavailable, retry shortly"
    ),
    Code.invite_required: ErrorSpec(403, "An invite code is needed"),
    Code.invalid_invite: ErrorSpec(403, "That invite code cannot be used"),
    Code.signup_closed: ErrorSpec(403, "New accounts are not open"),
    Code.weak_password: ErrorSpec(422, "The password is too weak"),
    Code.invalid_email: ErrorSpec(422, "The email address is not valid"),
    Code.email_taken: ErrorSpec(409, "That email already has an account"),
    Code.login_session_expired: ErrorSpec(400, "The sign-in page expired"),
    Code.no_household: ErrorSpec(403, "You are not in a household yet"),
    Code.unknown_flag: ErrorSpec(404, "No flag has that name"),
    Code.already_in_household: ErrorSpec(403, "You already belong to a household"),
    Code.household_exists: ErrorSpec(403, "This deploy already has its household"),
    Code.lookup_failed: ErrorSpec(502, "The food lookup failed, retry shortly"),
    Code.needs_macros: ErrorSpec(400, "The food needs its calories and macros"),
    Code.quick_logged_food: ErrorSpec(400, "That food came from a quick log"),
    Code.meal_totals_from_items: ErrorSpec(
        400, "A meal's totals are the sum of its items"
    ),
    Code.meal_locked: ErrorSpec(400, "That meal has no items, so it is locked"),
    Code.meal_needs_item: ErrorSpec(400, "A meal needs at least one item"),
    Code.last_product_numbers: ErrorSpec(
        409, "That is the last product with numbers for the food"
    ),
    Code.last_numbers: ErrorSpec(409, "Those are the last numbers for the food"),
    Code.foods_without_numbers: ErrorSpec(
        409, "Some foods are missing calories, protein, carbs or fat"
    ),
    Code.numbers_not_ready: ErrorSpec(
        409,
        "Some foods are missing calories, protein, carbs or fat, and foods are not "
        "matched to ingredients yet",
    ),
    Code.unknown_concept: ErrorSpec(400, "That is not a known ingredient"),
    Code.not_a_plain_food: ErrorSpec(400, "Only a plain food has an ingredient"),
}


class ApiError(Exception):
    """A typed, reportable failure. ``ext`` members are added to the problem body."""

    def __init__(
        self,
        code: Code,
        detail: str | None = None,
        *,
        headers: Sequence[tuple[str, str]] = (),
        next_step: str | None = None,
        **ext: Any,
    ) -> None:
        super().__init__(detail or CODES[code].title)
        self.code = code
        self.detail = detail
        self.ext = ext
        # What an agent does next, in place of the code's usual hint (``agent_hint``).
        # A tool's answer carries it; the problem body never does.
        self.next_step = next_step
        # Sent with the answer, repeated names kept (two Set-Cookie lines).
        self.headers = tuple(headers)

    @property
    def spec(self) -> ErrorSpec:
        return CODES[self.code]


def problem_body(error: ApiError) -> dict[str, Any]:
    """The RFC 9457 body of ``error``; ``detail`` and the extras only when present."""
    spec = error.spec
    body: dict[str, Any] = {
        "type": f"{TYPE_PREFIX}{error.code}",
        "title": spec.title,
        "status": spec.status,
    }
    if error.detail is not None:
        body["detail"] = error.detail
    body["code"] = error.code.value
    body.update(error.ext)
    return body


def problem_response(
    error: ApiError, headers: dict[str, str] | None = None
) -> JSONResponse:
    response = JSONResponse(
        problem_body(error),
        status_code=error.spec.status,
        media_type=PROBLEM_JSON,
        headers=headers,
    )
    for name, value in error.headers:
        response.headers.append(name, value)
    return response


def tool_error(text: str) -> ToolResult:
    """An ``isError`` tool result that is text only, as the recorded errors are.

    207 of the 212 errors recorded from the TS server have no ``structuredContent``; the five that do
    are ``dismiss_notice`` results the handler builds itself. So nothing here adds a
    ``code`` or any other structured member: a handler that needs one returns its own
    ``ToolResult`` and core sends it as it is.
    """
    return ToolResult(content=[TextContent(text=text)], is_error=True)


def to_tool_result(error: ApiError) -> ToolResult:
    """An ``ApiError`` a tool raised, as ``withAnalytics`` answers a thrown error.

    ``Error: <message>`` (``apps/server/src/analytics.ts``). The REST problem body keeps
    its ``detail`` without the prefix: the prefix belongs to the tool text alone.
    """
    return tool_error(f"Error: {error.detail or error.spec.title}{agent_hint(error)}")


def agent_hint(error: ApiError) -> str:
    """What an agent does about an error, after its message (the tools gain no field,
    so the text carries it). For ``needs_macros``: ask the person, then call
    ``upsert_food`` with the missing numbers (the tool that was refused can be that
    one, so it says what the call holds, not to call it) on the basis the food's
    numbers are on: per 100 g, or per 100 ml for a food that has them per 100 ml. Only
    an edit that leaves the numbers it has as they are keeps that basis. The id to fill
    can be the usual product's, not the food the write names; a new product is made
    with its ``generic_food_id``. For the two refusals that keep a food's last numbers: ask the person, and name no way
    around, since what helps differs (a food that is to be filed can have no usual
    product, and one that is being cleared has just lost its own numbers). An error
    that carries its own ``next_step`` says that instead."""
    if error.next_step is not None:
        return error.next_step
    if error.code is Code.last_product_numbers or error.code is Code.last_numbers:
        return (
            " Nothing was changed, because the food would be left without numbers. "
            "Ask the person whether to leave it as it is or to give it other numbers "
            "first."
        )
    if error.code is not Code.needs_macros:
        return ""
    foods = cast(list[dict[str, Any]], error.ext.get("foods") or [])
    targets = [
        f"food_id {f['food_id']}" if f.get("food_id") else f"the name {f['name']!r}"
        for f in foods
    ]
    return (
        " Ask the person for what is missing, then call upsert_food with it (per 100 g, "
        "or per 100 ml for a food whose numbers are per 100 ml)"
        f"{' for ' + ', '.join(targets) if targets else ''}. Leave the numbers a food "
        "already has as they are; a new food needs all four, and a new product keeps "
        "its generic_food_id. Then send any other refused write again, naming a new "
        "food by its food_id."
    )


def unexpected_tool_result(error: Exception) -> ToolResult:
    """Anything a tool raised that is not an ``ApiError``: ``Error: <message>``.

    The TypeScript server answers it the same way, whatever the exception, and not as
    FastMCP's ``Error calling tool '<name>': ...``. The caller logs the traceback. A
    database error says its primary message alone, as Bun.sql's does
    (``db.error_message``): never psycopg's DETAIL or CONTEXT lines.
    """
    return tool_error(f"Error: {error_message(error)}")


# The framework's own HTTP errors (an unknown path, a wrong method, and what
# ``fastapi.security`` and Starlette raise) by status: the answer keeps the status and
# says it with the registry's code for it.
_HTTP_STATUS_CODES: dict[int, Code] = {
    400: Code.bad_request,
    401: Code.unauthenticated,
    403: Code.forbidden,
    404: Code.not_found,
    405: Code.method_not_allowed,
    409: Code.conflict,
    413: Code.payload_too_large,
    415: Code.unsupported_media_type,
    422: Code.invalid_input,
    429: Code.rate_limited,
}


def code_for_http_status(status: int) -> Code:
    """The registry code for a framework ``HTTPException`` status.

    A status with no code of its own is a bad request when it is the client's
    (``4xx``) and an internal error when it is ours; a validation error is never what
    an unmapped status means.
    """
    code = _HTTP_STATUS_CODES.get(status)
    if code is not None:
        return code
    return Code.internal if status >= 500 else Code.bad_request


def _loc_path(loc: tuple[Any, ...]) -> str:
    return ".".join(str(part) for part in loc)


def invalid_input(errors: Iterable[tuple[str, str]]) -> ApiError:
    """``invalid_input`` for ``(path, message)`` pairs: REST and MCP report one shape."""
    listed = [{"path": path, "message": message} for path, message in errors]
    detail = "; ".join(
        f"{e['path']}: {e['message']}" if e["path"] else e["message"] for e in listed
    )
    return ApiError(Code.invalid_input, detail or None, errors=listed)


def _issues(errors: Iterable[Mapping[str, Any]]) -> list[tuple[str, str]]:
    """``(path, message)`` per issue; a ``core/zod`` error is one per zod issue."""
    out: list[tuple[str, str]] = []
    for e in errors:
        path = _loc_path(tuple(e["loc"]))
        ctx = cast(dict[str, Any], e.get("ctx") or {})
        issues = ctx.get("issues")
        if e.get("type") == "zod" and isinstance(issues, list):
            out.extend((path, str(m)) for m in cast(list[Any], issues))
        else:
            out.append((path, str(e["msg"])))
    return out


def pydantic_issues(error: PydanticValidationError) -> list[tuple[str, str]]:
    """``(path, message)`` for each issue of a pydantic ``ValidationError``."""
    return _issues(error.errors())


def validation_text(tool: str, errors: Iterable[tuple[str, str]]) -> str:
    """The text of a refused tool call, as the TypeScript server writes it.

    ``Input validation error: Invalid arguments for tool <name>: <path>: <message>``,
    several issues joined by ``, `` and an issue with no path just its message (the MCP
    SDK's own rule). The message wording is the validator's: zod's there, pydantic's
    here, and the parity check compares tool and paths only (tests/support/parity.py).
    """
    issues = ", ".join(
        f"{path}: {message}" if path else message for path, message in errors
    )
    return f"Input validation error: Invalid arguments for tool {tool}: {issues}"


# What a write that lost a lock race says (a deadlock Postgres broke, or a
# serialization failure): nothing was saved, and trying again works.
CONCURRENT_CHANGE = "Someone else changed this at the same time. Try again."


def lost_a_lock_race(error: BaseException) -> bool:
    """Whether ``error`` (or what it wraps: ``DatabaseError`` keeps the driver's
    error as its cause) is a transaction Postgres rolled back for a concurrent one:
    a deadlock it broke, or a serialization failure (SQLSTATE class 40)."""
    current: BaseException | None = error
    for _ in range(4):
        if current is None:
            return False
        if isinstance(current, psycopg.Error) and (current.sqlstate or "").startswith(
            "40"
        ):
            return True
        current = current.__cause__
    return False


# The OAuth paths at the root (core/auth/routes.py), each served on one method only.
OAUTH_FORM_PATHS = frozenset({"/register", "/authorize", "/approve", "/token"})


def install_error_handlers(app: FastAPI) -> None:
    """Make every failure of ``app`` a problem+json answer from the registry."""

    async def on_api_error(_: Request, exc: Exception) -> JSONResponse:
        return problem_response(cast(ApiError, exc))

    async def on_validation(_: Request, exc: Exception) -> JSONResponse:
        invalid = cast(RequestValidationError, exc)
        # Only the place and the message: an issue's ``input`` can be raw bytes that
        # are not UTF-8, which the JSON encoder cannot turn into text.
        return problem_response(invalid_input(_issues(invalid.errors())))

    async def on_http(request: Request, exc: Exception) -> Response:
        http = cast(StarletteHTTPException, exc)
        if http.status_code == 405 and request.url.path in OAUTH_FORM_PATHS:
            # The TS app had no route for any other method on these paths: Hono's
            # plain 404, never a JSON body a person who opened one would see.
            return PlainTextResponse(
                "404 Not Found",
                404,
                headers={"content-type": "text/plain; charset=UTF-8"},
            )
        headers = dict(http.headers) if http.headers else None
        return problem_response(
            ApiError(code_for_http_status(http.status_code)), headers
        )

    # Normally an unhandled exception is answered inside the middleware stack
    # (``UnhandledErrorMiddleware``, so it keeps the security and CORS headers); this is
    # what remains for one raised outside it.
    async def on_unknown(_: Request, __: Exception) -> JSONResponse:
        return problem_response(ApiError(Code.internal))

    # A write that lost a lock race to another one (the api takes its row locks in
    # one order, so this is the rare case that order does not cover) rolled back
    # whole: a 409 the web answers in place, not a server fault. Any other database
    # failure goes on to the unhandled-error answer (500, logged).
    async def on_database_error(request: Request, exc: Exception) -> JSONResponse:
        if not lost_a_lock_race(exc):
            raise exc
        logger.warning(
            "[db] %s %s lost a lock race: %s",
            request.method,
            redact_path_for_access_log(request.url.path),
            exc,
        )
        return problem_response(ApiError(Code.conflict, CONCURRENT_CHANGE))

    app.add_exception_handler(ApiError, on_api_error)
    app.add_exception_handler(RequestValidationError, on_validation)
    app.add_exception_handler(StarletteHTTPException, on_http)
    app.add_exception_handler(DatabaseError, on_database_error)
    app.add_exception_handler(psycopg.Error, on_database_error)
    app.add_exception_handler(Exception, on_unknown)


class ProblemField(BaseModel):
    """One field the request got wrong (``invalid_input``)."""

    path: str
    message: str


class Problem(BaseModel):
    """The body of every error answer: RFC 9457 plus our stable ``code``."""

    model_config = ConfigDict(extra="allow")

    type: str
    title: str
    status: int
    detail: str | None = None
    code: Code
    errors: list[ProblemField] | None = None


def problem_responses(*codes: Code) -> dict[int | str, dict[str, Any]]:
    """The ``responses=`` entries a route declares for the errors it can raise."""
    return {
        CODES[code].status: {"model": Problem, "description": CODES[code].title}
        for code in codes
    }


def install_problem_schema(
    app: FastAPI, extra_schemas: Sequence[type[BaseModel]] = ()
) -> None:
    """Make the contract say what the wire does: errors are ``application/problem+json``.

    FastAPI documents an error model under ``application/json``; the handlers above
    answer with ``application/problem+json``, so the contract is rewritten to match
    and always carries the ``Problem`` schema the generated client names, plus
    ``extra_schemas``: bodies a route reads raw and names only through a ``$ref``.
    """
    base = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema
        spec = base()
        schemas = spec.setdefault("components", {}).setdefault("schemas", {})
        if "Problem" not in schemas:
            schemas["Problem"] = Problem.model_json_schema(
                ref_template="#/components/schemas/{model}"
            )
        for model in extra_schemas:
            schemas.setdefault(
                model.__name__,
                model.model_json_schema(ref_template="#/components/schemas/{model}"),
            )
        for item in spec.get("paths", {}).values():
            for operation in item.values():
                for status, response in operation.get("responses", {}).items():
                    if not status.isdigit() or int(status) < 400:
                        continue
                    content = response.get("content", {})
                    if "application/json" in content:
                        content[PROBLEM_JSON] = content.pop("application/json")
        app.openapi_schema = spec
        return spec

    app.openapi = openapi  # pyright: ignore[reportAttributeAccessIssue]


_UNPLACEABLE = (
    pg_errors.DatetimeFieldOverflow,
    pg_errors.InvalidDatetimeFormat,
    pg_errors.InvalidTimeZoneDisplacementValue,
)


@contextmanager
def placeable_days() -> Generator[None]:
    """A day Postgres cannot place on its timeline (past year 9999, or one
    ``Date.UTC`` rolls far out) is the caller's input, not a server fault: 422
    ``invalid_input`` with the database's words."""
    try:
        yield
    except DatabaseError as error:
        if isinstance(error.__cause__, _UNPLACEABLE):
            raise ApiError(Code.invalid_input, str(error)) from error
        raise
