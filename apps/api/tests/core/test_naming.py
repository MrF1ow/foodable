"""core/naming.py: the I19 names inside the api fail a test when they break the rule.

Over the real names: every error code, every flag, every job a domain declares, and
every operationId and ``/api/v1`` path of the app as P5 composes it.
"""

from typing import Any

import pytest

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
