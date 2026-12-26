"""core/errors.py: one registry of error codes, one problem+json shape."""

import ast
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.security import HTTPBearer
from psycopg import errors as pg_errors
from pydantic import BaseModel

from foodable_api.core.db import db_failed
from foodable_api.core.errors import (
    CODES,
    CONCURRENT_CHANGE,
    ApiError,
    Code,
    install_error_handlers,
    invalid_input,
    to_tool_result,
    unexpected_tool_result,
    validation_text,
)
from foodable_api.main import create_app
from foodable_api.registry import Domain
from tests.support.app import make_settings, serving

PACKAGE = Path(__file__).parent.parent.parent / "foodable_api"


def test_every_code_has_a_spec_and_every_spec_a_code() -> None:
    assert set(CODES) == set(Code)
    for code, spec in CODES.items():
        assert 400 <= spec.status <= 599, code
        assert spec.title, code


class _CodeUses(ast.NodeVisitor):
    """Collects every ``Code.<name>`` a module mentions, minus the ``CODES`` table."""

    def __init__(self, skip_registry: bool) -> None:
        self.skip_registry = skip_registry
        self.used: set[str] = set()

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if (
            self.skip_registry
            and isinstance(node.target, ast.Name)
            and node.target.id == "CODES"
        ):
            # The registry lists every code, so it cannot tell a used one from a dead one.
            return
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.value, ast.Name) and node.value.id == "Code":
            self.used.add(node.attr)
        self.generic_visit(node)


def _code_uses(source: str, skip_registry: bool) -> set[str]:
    visitor = _CodeUses(skip_registry)
    visitor.visit(ast.parse(source))
    return visitor.used


def _codes_used_by_the_package() -> set[str]:
    used: set[str] = set()
    for path in sorted(PACKAGE.rglob("*.py")):
        used |= _code_uses(path.read_text(encoding="utf-8"), skip_registry=True)
    return used


def test_every_code_is_raised_or_mapped_by_some_code_path() -> None:
    # A spec nothing uses is dead weight in the contract (it is listed in the
    # `Problem.code` enum), so a code lives only as long as a path raises or maps it.
    unused = {code.name for code in Code} - _codes_used_by_the_package()
    assert unused == set(), f"no code path uses {sorted(unused)}: use or remove them"


def test_the_use_scan_sees_a_use_and_ignores_the_registry_table() -> None:
    raised = "raise ApiError(Code.not_found)\nx = ApiError(Code.conflict, 'taken')"
    registry = 'CODES: dict[Code, ErrorSpec] = {Code.never: ErrorSpec(500, "x")}'
    assert _code_uses(raised, skip_registry=True) == {"not_found", "conflict"}
    assert _code_uses(registry, skip_registry=True) == set()
    assert _code_uses(registry, skip_registry=False) == {"never"}


def test_codes_are_snake_case_and_equal_their_names() -> None:
    # Error codes are snake_case; the wire value is the enum's name.
    for code in Code:
        assert code.value == code.name
        assert code.value == code.value.lower()
        assert " " not in code.value
        assert "-" not in code.value


class Body(BaseModel):
    amount: int


def _app() -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/refused")
    async def refused() -> None:  # pyright: ignore[reportUnusedFunction]
        raise ApiError(Code.not_found, "No such thing", thing="meal")

    @app.get("/plain")
    async def plain() -> None:  # pyright: ignore[reportUnusedFunction]
        raise ApiError(Code.not_found)

    @app.post("/validated")
    async def validated(body: Body) -> Body:  # pyright: ignore[reportUnusedFunction]
        return body

    @app.get("/boom")
    async def boom() -> None:  # pyright: ignore[reportUnusedFunction]
        raise RuntimeError("password=hunter2 at /srv/secret/path.py")

    @app.post("/deadlock")
    async def deadlock() -> None:  # pyright: ignore[reportUnusedFunction]
        raise db_failed("record stock movement", pg_errors.DeadlockDetected("deadlock"))

    @app.post("/serialization")
    async def serialization() -> None:  # pyright: ignore[reportUnusedFunction]
        raise pg_errors.SerializationFailure("could not serialize access")

    @app.post("/other-db-failure")
    async def other() -> None:  # pyright: ignore[reportUnusedFunction]
        raise db_failed("add food", pg_errors.UniqueViolation("duplicate key"))

    return app


@pytest.fixture
async def client() -> Any:
    transport = httpx.ASGITransport(app=_app(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        yield c


async def test_an_api_error_is_problem_json_with_its_code_and_extras(
    client: httpx.AsyncClient,
) -> None:
    res = await client.get("/refused")
    assert res.status_code == CODES[Code.not_found].status
    assert res.headers["content-type"] == "application/problem+json"
    assert res.json() == {
        "type": "urn:foodable:error:not_found",
        "title": CODES[Code.not_found].title,
        "status": 404,
        "detail": "No such thing",
        "code": "not_found",
        "thing": "meal",
    }


async def test_detail_is_omitted_when_the_error_has_none(
    client: httpx.AsyncClient,
) -> None:
    body = (await client.get("/plain")).json()
    assert "detail" not in body
    assert body["code"] == "not_found"


async def test_a_validation_error_is_invalid_input_with_paths(
    client: httpx.AsyncClient,
) -> None:
    res = await client.post("/validated", json={"amount": "lots"})
    assert res.status_code == 422
    assert res.headers["content-type"] == "application/problem+json"
    body = res.json()
    assert body["code"] == "invalid_input"
    assert body["type"] == "urn:foodable:error:invalid_input"
    assert [e["path"] for e in body["errors"]] == ["body.amount"]
    assert all(isinstance(e["message"], str) and e["message"] for e in body["errors"])


async def test_an_unknown_route_is_not_found_problem_json(
    client: httpx.AsyncClient,
) -> None:
    res = await client.get("/nope")
    assert res.status_code == 404
    assert res.headers["content-type"] == "application/problem+json"
    assert res.json()["code"] == "not_found"


async def test_a_wrong_method_is_method_not_allowed_problem_json(
    client: httpx.AsyncClient,
) -> None:
    res = await client.delete("/refused")
    assert res.status_code == 405
    assert res.json()["code"] == "method_not_allowed"


@pytest.mark.parametrize("path", ["/deadlock", "/serialization"])
async def test_a_write_that_lost_a_lock_race_is_a_conflict_to_try_again(
    client: httpx.AsyncClient, path: str
) -> None:
    """Postgres rolled the whole write back (a deadlock it broke, a serialization
    failure): a 409 the web answers in place, not a 500 and its error page."""
    res = await client.post(path)
    assert res.status_code == 409
    assert res.json()["code"] == "conflict"
    assert res.json()["detail"] == CONCURRENT_CHANGE


async def test_any_other_database_failure_is_still_internal(
    client: httpx.AsyncClient,
) -> None:
    res = await client.post("/other-db-failure")
    assert res.status_code == 500
    assert res.json()["code"] == "internal"


async def test_an_unknown_exception_is_internal_and_leaks_nothing(
    client: httpx.AsyncClient,
) -> None:
    res = await client.get("/boom")
    assert res.status_code == 500
    assert res.headers["content-type"] == "application/problem+json"
    assert res.json() == {
        "type": "urn:foodable:error:internal",
        "title": CODES[Code.internal].title,
        "status": 500,
        "code": "internal",
    }
    assert "hunter2" not in res.text
    assert "secret" not in res.text


def test_to_tool_result_is_an_mcp_error_with_the_error_prefixed_text_only() -> None:
    result = to_tool_result(ApiError(Code.not_found, "No meal with that id."))
    wire = result.to_mcp_result()
    dumped = json.loads(wire.model_dump_json(by_alias=True, exclude_none=True))  # type: ignore[union-attr]
    assert dumped["isError"] is True
    assert dumped["content"] == [
        {"type": "text", "text": "Error: No meal with that id."}
    ]
    # The recorded errors are text only (207 of 212): no structuredContent is added.
    assert "structuredContent" not in dumped


def needs_macros_error() -> ApiError:
    return ApiError(
        Code("needs_macros"),
        "Dry Pasta needs its protein, carbs and fat before it can be used.",
        missing=["protein_g", "carbs_g", "fat_g"],
        food_id="f-1",
        name="Dry Pasta",
        foods=[
            {"food_id": "f-1", "name": "Dry Pasta", "missing": ["protein_g"]},
            {"food_id": None, "name": "Noodles", "missing": ["calories"]},
        ],
    )


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("needs_macros", 400),
        ("quick_logged_food", 400),
        ("meal_totals_from_items", 400),
        ("meal_locked", 400),
        ("meal_needs_item", 400),
        ("last_product_numbers", 409),
        ("last_numbers", 409),
        ("foods_without_numbers", 409),
        ("numbers_not_ready", 409),
        ("unknown_concept", 400),
        ("not_a_plain_food", 400),
    ],
)
async def test_the_macro_refusals_have_their_status(code: str, status: int) -> None:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/refused")
    async def refused() -> None:
        raise ApiError(Code(code), "Refused.")

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        res = await c.get("/refused")
    assert res.status_code == status
    assert res.json()["code"] == code
    assert res.json()["title"] == CODES[Code(code)].title


@pytest.mark.parametrize("code", ["foods_without_numbers", "numbers_not_ready"])
def test_the_switch_refusals_say_foods_lack_calories_protein_carbs_or_fat(
    code: str,
) -> None:
    """A food with one to three macros is listed too, so the title is not "no
    numbers"."""
    title = CODES[Code(code)].title
    assert title.startswith("Some foods are missing calories, protein, carbs or fat")
    assert "no numbers" not in title


def test_needs_macros_tells_an_agent_to_call_upsert_food_with_what_is_missing() -> None:
    wire = to_tool_result(needs_macros_error()).to_mcp_result()
    text = json.loads(wire.model_dump_json(by_alias=True, exclude_none=True))[  # type: ignore[union-attr]
        "content"
    ][0]["text"]
    assert text.startswith(
        "Error: Dry Pasta needs its protein, carbs and fat before it can be used. "
    )
    assert text.endswith(
        " Ask the person for what is missing, then call upsert_food with it (per 100 g, "
        "or per 100 ml for a food whose numbers are per 100 ml) for food_id f-1, the "
        "name 'Noodles'. Leave the numbers a food already has as they are; a new food "
        "needs all four, and a new product keeps its generic_food_id. Then send any "
        "other refused write again, naming a new food by its food_id."
    )


@pytest.mark.parametrize("code", ["last_product_numbers", "last_numbers"])
def test_the_refusals_that_keep_a_food_s_last_numbers_tell_an_agent_what_to_do(
    code: str,
) -> None:
    error = ApiError(Code(code), "These are the last numbers for Rice.", food_id="f-2")
    wire = to_tool_result(error).to_mcp_result()
    text = json.loads(wire.model_dump_json(by_alias=True, exclude_none=True))[  # type: ignore[union-attr]
        "content"
    ][0]["text"]
    assert text == (
        "Error: These are the last numbers for Rice. Nothing was changed, because the "
        "food would be left without numbers. Ask the person whether to leave it as it "
        "is or to give it other numbers first."
    )


def test_other_errors_carry_no_agent_hint() -> None:
    wire = to_tool_result(ApiError(Code.not_found, "No meal.")).to_mcp_result()
    text = json.loads(wire.model_dump_json(by_alias=True, exclude_none=True))[  # type: ignore[union-attr]
        "content"
    ][0]["text"]
    assert text == "Error: No meal."


async def test_needs_macros_is_a_400_problem_with_the_foods_that_are_short() -> None:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/short")
    async def short() -> None:
        raise needs_macros_error()

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        res = await c.get("/short")
    assert res.status_code == 400
    body = res.json()
    assert body["code"] == "needs_macros"
    assert body["missing"] == ["protein_g", "carbs_g", "fat_g"]
    assert body["food_id"] == "f-1"
    assert body["name"] == "Dry Pasta"
    assert [f["name"] for f in body["foods"]] == ["Dry Pasta", "Noodles"]


def test_an_unwrapped_database_error_reaches_the_agent_without_detail_or_context() -> (
    None
):
    """Bun.sql's message is the primary one: no CONTEXT (bound values) or DETAIL."""
    raw = pg_errors.InvalidTextRepresentation(
        'invalid input syntax for type uuid: "nope"\n'
        "CONTEXT:  unnamed portal parameter $1 = '...'"
    )
    result = unexpected_tool_result(raw)
    assert result.content[0].text == (  # type: ignore[union-attr]
        'Error: invalid input syntax for type uuid: "nope"'
    )


def test_to_tool_result_falls_back_to_the_title() -> None:
    result = to_tool_result(ApiError(Code.not_found))
    assert result.content[0].text == f"Error: {CODES[Code.not_found].title}"  # type: ignore[union-attr]


def test_validation_text_joins_issues_with_a_comma_and_drops_an_empty_path() -> None:
    text = validation_text("log_meal", [("name", "Field required"), ("", "Bad body")])
    assert text == (
        "Input validation error: Invalid arguments for tool log_meal: "
        "name: Field required, Bad body"
    )


def test_the_rest_validation_detail_keeps_its_semicolons() -> None:
    error = invalid_input([("name", "Field required"), ("days", "Too small")])
    assert error.detail == "name: Field required; days: Too small"


# ---- the framework's own HTTP errors keep their status ----

# What a route or a framework helper (fastapi.security, Starlette) raises, and what
# the api answers: the same status, under the registry code that names it.
HTTP_ERRORS: list[tuple[int, Code]] = [
    (400, Code.bad_request),
    (401, Code.unauthenticated),
    (403, Code.forbidden),
    (404, Code.not_found),
    (405, Code.method_not_allowed),
    (409, Code.conflict),
    (413, Code.payload_too_large),
    (415, Code.unsupported_media_type),
    (422, Code.invalid_input),
    (429, Code.rate_limited),
]


def _raising_app() -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/http/{status}")
    async def http_error(status: int) -> None:  # pyright: ignore[reportUnusedFunction]
        raise HTTPException(
            status, headers={"WWW-Authenticate": "Bearer", "Retry-After": "7"}
        )

    return app


@pytest.fixture
async def raising() -> Any:
    transport = httpx.ASGITransport(app=_raising_app(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        yield c


@pytest.mark.parametrize(("status", "code"), HTTP_ERRORS)
async def test_a_framework_http_error_keeps_its_status_under_its_own_code(
    raising: httpx.AsyncClient, status: int, code: Code
) -> None:
    assert CODES[code].status == status
    res = await raising.get(f"/http/{status}")
    assert res.status_code == status
    assert res.headers["content-type"] == "application/problem+json"
    body = res.json()
    assert body["code"] == code.value
    assert body["status"] == status
    assert body["type"] == f"urn:foodable:error:{code.value}"
    assert body["title"] == CODES[code].title


@pytest.mark.parametrize(("status", "code"), HTTP_ERRORS)
async def test_a_framework_http_error_keeps_the_headers_it_set(
    raising: httpx.AsyncClient, status: int, code: Code
) -> None:
    res = await raising.get(f"/http/{status}")
    assert res.headers["www-authenticate"] == "Bearer"
    assert res.headers["retry-after"] == "7"


@pytest.mark.parametrize("status", [402, 406, 408, 410, 416, 418, 431, 451])
async def test_any_other_client_error_is_a_bad_request_not_a_validation_error(
    raising: httpx.AsyncClient, status: int
) -> None:
    res = await raising.get(f"/http/{status}")
    assert res.status_code == 400
    assert res.json()["code"] == Code.bad_request.value


@pytest.mark.parametrize("status", [500, 502, 503])
async def test_a_framework_server_error_is_internal_and_says_nothing_more(
    raising: httpx.AsyncClient, status: int
) -> None:
    res = await raising.get(f"/http/{status}")
    assert res.status_code == 500
    assert res.json()["code"] == Code.internal.value


async def test_security_helpers_answer_unauthenticated_not_invalid_input() -> None:
    # What the session and bearer checks do: fastapi.security raises the
    # HTTPException, the app's handlers decide what the client sees.
    router = APIRouter()

    @router.get("/api/v1/probe/unauth")
    async def unauth() -> None:  # pyright: ignore[reportUnusedFunction]
        raise HTTPException(401, headers={"WWW-Authenticate": "Bearer"})

    @router.get("/api/v1/probe/bearer")
    async def bearer(  # pyright: ignore[reportUnusedFunction]
        _: Any = Depends(HTTPBearer()),  # noqa: B008
    ) -> dict[str, str]:
        return {}

    app = create_app(make_settings(), domains=[Domain(name="probe", router=router)])
    async with serving(app) as client:
        for path in ("/api/v1/probe/unauth", "/api/v1/probe/bearer"):
            res = await client.get(path)
            assert res.status_code == 401, path
            assert res.json()["code"] == "unauthenticated", path
            assert res.headers["content-type"] == "application/problem+json", path
        assert (await client.get("/api/v1/probe/unauth")).headers[
            "www-authenticate"
        ] == "Bearer"
