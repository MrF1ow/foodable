"""openapi.py: the contract, generated from the app (I13, Q22)."""

import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from foodable_api.core.errors import Code
from foodable_api.openapi import build_spec, render

API_DIR = Path(__file__).parent.parent
PACKAGE = API_DIR / "foodable_api"
COMMITTED = API_DIR.parent.parent / "packages" / "contract" / "openapi.json"


def operations(spec: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (path, method, operation)
        for path, item in spec["paths"].items()
        for method, operation in item.items()
    ]


def test_the_spec_is_openapi_3_with_the_contracts_own_version() -> None:
    spec = build_spec()
    assert spec["openapi"].startswith("3.")
    # The contract's version, not the release's: a release bump must not change it.
    assert spec["info"]["version"] == "1"
    root_version = json.loads((API_DIR.parent.parent / "package.json").read_text())[
        "version"
    ]
    assert root_version not in json.dumps(spec)


def test_the_health_routes_are_in_the_contract_under_their_own_tag() -> None:
    spec = build_spec()
    ops = {(p, m): o for p, m, o in operations(spec)}
    assert ops[("/healthz", "get")]["tags"] == ["health"]
    assert ops[("/readyz", "get")]["tags"] == ["health"]


def test_every_operation_id_is_domain_verb_resource_in_snake_case() -> None:
    # I8, I19: <domain>_<verb>_<resource>.
    ids = [o["operationId"] for _, _, o in operations(build_spec())]
    assert ids, "the contract has no operations"
    assert len(ids) == len(set(ids))
    for operation_id in ids:
        assert re.fullmatch(r"[a-z]+_[a-z]+_[a-z]+(_[a-z]+)*", operation_id), (
            operation_id
        )


def test_every_error_response_is_problem_json_naming_the_problem_schema() -> None:
    spec = build_spec()
    seen = 0
    for path, method, operation in operations(spec):
        for status, response in operation["responses"].items():
            if int(status) < 400:
                continue
            seen += 1
            content = response["content"]
            assert list(content) == ["application/problem+json"], (path, method, status)
            assert content["application/problem+json"]["schema"] == {
                "$ref": "#/components/schemas/Problem"
            }
    assert seen > 0


def test_the_problem_schema_lists_every_registered_code() -> None:
    problem = build_spec()["components"]["schemas"]["Problem"]
    code = problem["properties"]["code"]
    codes = (
        code["enum"]
        if "enum" in code
        else build_spec()["components"]["schemas"]["Code"]["enum"]
    )
    assert sorted(codes) == sorted(c.value for c in Code)
    assert {"type", "title", "status", "code"} <= set(problem["required"])


def test_the_spec_does_not_depend_on_the_environment() -> None:
    first = render(build_spec())
    second = render(build_spec())
    assert first == second


def test_the_module_prints_the_same_spec_the_function_builds() -> None:
    run = subprocess.run(
        [sys.executable, "-m", "foodable_api.openapi"],
        cwd=API_DIR,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert json.loads(run.stdout) == build_spec()


def test_the_committed_contract_is_the_current_spec() -> None:
    # `bun run contract:gen` rewrites it; CI also fails on any diff.
    assert json.loads(COMMITTED.read_text(encoding="utf-8")) == build_spec()


def test_the_problem_media_type_has_one_definition_and_the_contract_does_not_copy_it() -> (
    None
):
    # core/errors.py owns PROBLEM_JSON; the contract's own module had a second, unused
    # copy that could drift from it.
    defined = [
        path.relative_to(PACKAGE).as_posix()
        for path in sorted(PACKAGE.rglob("*.py"))
        for node in ast.parse(path.read_text(encoding="utf-8")).body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "PROBLEM_JSON"
            for target in node.targets
        )
    ]
    assert defined == ["core/errors.py"]


def test_sign_in_and_sign_up_declare_their_form_and_json_bodies_and_the_303() -> None:
    # P15's typed client posts these as a browser form or as JSON (Q42); the routes
    # read the raw request, so the contract says what they read.
    spec = build_spec()
    schemas = spec["components"]["schemas"]
    for path, schema_name, extra in (
        ("/auth/login", "SignInForm", set[str]()),
        ("/auth/signup", "SignUpForm", {"invite_code"}),
    ):
        operation = spec["paths"][path]["post"]
        body = operation["requestBody"]
        assert body["required"] is True
        assert sorted(body["content"]) == [
            "application/json",
            "application/x-www-form-urlencoded",
        ]
        for media in body["content"].values():
            assert media["schema"] == {"$ref": f"#/components/schemas/{schema_name}"}
        schema = schemas[schema_name]
        assert sorted(schema["required"]) == ["email", "password"]
        assert set(schema["properties"]) == {
            "email",
            "password",
            "session_id",
            "ls",
            "next",
            *extra,
        }
        see_other = operation["responses"]["303"]
        assert "content" not in see_other
        assert see_other["headers"]["Location"]["schema"] == {"type": "string"}


def test_logout_declares_the_204_and_the_browser_303() -> None:
    responses = build_spec()["paths"]["/auth/logout"]["post"]["responses"]
    assert {"204", "303"} <= set(responses)
