"""core/naming.py: the I19 names inside the api fail a test when they break the rule.

Over the real names: every error code, every flag, every job a domain declares, and
every operationId and ``/api/v1`` path of the app as P5 composes it.
"""

import ast
from pathlib import Path
from typing import Any, cast

import pytest

import foodable_api.domains
from foodable_api.core.errors import Code
from foodable_api.core.flags import FLAGS
from foodable_api.core.naming import (
    api_path_problem,
    error_code_problem,
    kebab_name_problem,
    operation_id_problem,
)
from foodable_api.main import create_app
from foodable_api.registry import DOMAINS
from tests.support.app import make_settings


def composed_openapi() -> dict[str, Any]:
    return create_app(make_settings()).openapi()


def operations() -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (path, method, op)
        for path, item in composed_openapi()["paths"].items()
        for method, op in item.items()
    ]


def test_every_error_code_is_snake_case() -> None:
    assert [p for c in Code if (p := error_code_problem(c.value))] == []


def test_every_flag_is_kebab_case() -> None:
    assert [p for n in FLAGS if (p := kebab_name_problem("flag", n))] == []


def test_every_job_a_domain_declares_is_kebab_case() -> None:
    names = [
        job.name for domain in DOMAINS for job in getattr(domain, "jobs", None) or ()
    ]
    assert [p for n in names if (p := kebab_name_problem("job", n))] == []


def test_every_operation_id_is_domain_verb_resource() -> None:
    found = [(path, op.get("operationId")) for path, _, op in operations()]
    assert all(op_id for _, op_id in found), found
    assert [p for _, op_id in found if (p := operation_id_problem(str(op_id)))] == []


def test_every_api_v1_path_is_kebab_case_and_plural() -> None:
    paths = {path for path, _, _ in operations()}
    assert "/api/v1/me/sessions/revoke-all" in paths
    assert [p for path in sorted(paths) if (p := api_path_problem(path))] == []


@pytest.mark.parametrize(
    "code", ["invalidInput", "Invalid_input", "invalid-input", "_x", "x__y"]
)
def test_a_code_that_is_not_snake_case_fails(code: str) -> None:
    assert error_code_problem(code) is not None


@pytest.mark.parametrize("name", ["restockRunner", "restock_runner", "Restock", "a--b"])
def test_a_flag_or_job_that_is_not_kebab_case_fails(name: str) -> None:
    assert kebab_name_problem("job", name) is not None


@pytest.mark.parametrize(
    "op_id", ["listFlags", "flags_list", "flags-list-flags", "Flags_list_flags"]
)
def test_an_operation_id_that_is_not_domain_verb_resource_fails(op_id: str) -> None:
    assert operation_id_problem(op_id) is not None


@pytest.mark.parametrize(
    ("path", "ok"),
    [
        ("/api/v1/flags", True),
        ("/api/v1/flags/{name}", True),
        ("/api/v1/kitchen/fridge-items/{id}/move", True),
        ("/api/v1/me", True),
        ("/api/v1/me/sessions/revoke-all", True),
        ("/api/v1/household", True),
        ("/api/v1/flag/{name}", False),
        ("/api/v1/kitchen/fridge_items", False),
        ("/api/v1/kitchen/fridgeItems/{id}", False),
        ("/api/v1/kitchen/fridge-item/{id}", False),
        ("/healthz", True),
    ],
)
def test_api_paths_must_be_kebab_case_with_plural_resources(
    path: str, ok: bool
) -> None:
    assert (api_path_problem(path) is None) is ok


def untyped_spots(
    schema: dict[str, Any], where: str, components: dict[str, Any]
) -> set[str]:
    """Every place in a JSON answer the contract cannot type: an object with no
    properties (a bare ``dict``), or ``Any``, at any depth, through ``$ref``s and
    through each non-null member of a union."""
    out: set[str] = set()

    def walk(s: dict[str, Any], at: str, seen: frozenset[str]) -> None:
        if "$ref" in s:
            name = str(s["$ref"]).rsplit("/", 1)[1]
            if name not in seen:
                walk(components[name], name, seen | {name})
            return
        for key in ("anyOf", "oneOf", "allOf"):
            if key in s:
                for member in s[key]:
                    if member.get("type") != "null":
                        walk(member, at, seen)
                return
        kind = s.get("type")
        if kind == "array":
            walk(s.get("items", {}), f"{at}[]", seen)
            return
        if kind not in (None, "object") or "enum" in s or "const" in s:
            return
        extra = s.get("additionalProperties")
        if isinstance(extra, dict) and extra:
            walk(cast("dict[str, Any]", extra), f"{at}{{}}", seen)
        elif "properties" not in s:
            out.add(at)
        for name, sub in s.get("properties", {}).items():
            walk(sub, f"{at}.{name}", seen)

    walk(schema, where, frozenset())
    return out


# Untyped on purpose, or until the phase that types them: ``Me.settings`` is the
# person's free-form settings map; the four item lists are typed when P15 rewires the
# pages that read them. ``ProductPageCheck`` is a ``MemberCheck`` plus its short
# reason, so it carries the same notices. ``LogSearchOff.hits[]`` are the same Open
# Food Facts results as ``FoodMatches.foods[]``, and ``NotificationRowOut.payload`` is a
# notification's free-form payload, as stored (P18). A new entry here needs the same
# kind of reason.
ACCEPTED_UNTYPED = {
    "Me.settings",
    "FoodDetailOut.notices[]",
    "FoodMatches.foods[]",
    "LogSearchOff.hits[]",
    "NotificationRowOut.payload",
    "MemberCheck.notices[]",
    "ProductPageCheck.notices[]",
    "UsualList.usuals[]",
}


def test_every_json_answer_has_a_response_model() -> None:
    # The generated client reads each answer through its model; a bare dict, at the
    # top or nested, is typed ``{[key: string]: unknown}`` and checks nothing.
    spec = composed_openapi()
    components = spec.get("components", {}).get("schemas", {})
    untyped: set[str] = set()
    for path, method, op in operations():
        for status, answer in op.get("responses", {}).items():
            content = answer.get("content", {})
            if status.startswith("2") and "application/json" in content:
                untyped |= untyped_spots(
                    content["application/json"].get("schema", {}),
                    f"{method.upper()} {path} {status}",
                    components,
                )
    assert untyped == ACCEPTED_UNTYPED


@pytest.mark.parametrize(
    ("schema", "spots"),
    [
        (
            {
                "anyOf": [
                    {"type": "object", "additionalProperties": True},
                    {"type": "null"},
                ]
            },
            {"r"},
        ),
        ({"type": "object", "properties": {"a": {"type": "string"}}}, set[str]()),
        ({"$ref": "#/components/schemas/Hit"}, set[str]()),
        ({"$ref": "#/components/schemas/Loose"}, {"Loose.items[]"}),
        ({"type": "array", "items": {}}, {"r[]"}),
        ({"type": "object", "additionalProperties": {"type": "integer"}}, set[str]()),
    ],
)
def test_the_gate_finds_an_untyped_answer_at_any_depth(
    schema: dict[str, Any], spots: set[str]
) -> None:
    components = {
        "Hit": {"type": "object", "properties": {"name": {"type": "string"}}},
        "Loose": {
            "type": "object",
            "properties": {"items": {"type": "array", "items": {"type": "object"}}},
        },
    }
    assert untyped_spots(schema, "r", components) == spots


# ---- I2 and Q40: a domain reads another domain through its service, never through
# its ``jobs`` or ``repository``. The few repository reads that predate the rule are
# listed, so a new one fails here instead of slipping in.

DOMAINS_DIR = Path(next(iter(foodable_api.domains.__path__)))
PRIVATE = ("repository", "jobs")

# (importing domain, imported domain, module): reads from before the rule.
GRANDFATHERED = {
    ("foods", "household", "repository"),
    ("foods", "rules", "repository"),
    ("kitchen", "foods", "repository"),
    ("kitchen", "rules", "repository"),
    ("recipes", "foods", "repository"),
    ("recipes", "rules", "repository"),
}


def _imported(node: ast.AST) -> list[tuple[str, str]]:
    """The (domain, module) pairs an import statement pulls in."""
    out: list[tuple[str, str]] = []
    if isinstance(node, ast.ImportFrom) and node.module:
        parts = node.module.split(".")
        if parts[:2] != ["foodable_api", "domains"] or len(parts) < 3:
            return out
        if len(parts) >= 4:
            out.append((parts[2], parts[3]))
        else:
            out.extend((parts[2], alias.name) for alias in node.names)
    elif isinstance(node, ast.Import):
        for alias in node.names:
            parts = alias.name.split(".")
            if parts[:2] == ["foodable_api", "domains"] and len(parts) >= 4:
                out.append((parts[2], parts[3]))
    return out


def cross_domain_private_imports() -> set[tuple[str, str, str]]:
    found: set[tuple[str, str, str]] = set()
    for path in sorted(DOMAINS_DIR.glob("*/*.py")):
        domain = path.parent.name
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            for other, module in _imported(node):
                if other != domain and module in PRIVATE:
                    found.add((domain, other, module))
    return found


def test_a_domain_reads_another_only_through_its_service() -> None:
    assert cross_domain_private_imports() - GRANDFATHERED == set()


def test_the_grandfathered_reads_are_still_real() -> None:
    # A read that goes away comes off the list, so the list only ever shrinks.
    assert GRANDFATHERED - cross_domain_private_imports() == set()
