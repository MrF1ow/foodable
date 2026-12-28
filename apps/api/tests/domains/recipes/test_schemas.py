"""The recipes REST answers give every closed set TS has a closed type, so the
contract the web builds on carries it (``packages/contract`` is made from this
OpenAPI)."""

import functools
from typing import Any

import pytest

from foodable_api.main import create_app
from tests.support.app import make_settings

# The unions in apps/server/src: RecipeImportStatus, RecipeSourceKind,
# RecipeProblemCode (domain/recipe-import.ts), RecipeVerification, a version
# line's change (domain/recipes.ts), VariantAction (domain/recipe-variants.ts),
# and ShareLinkKind; the problem code ``ingredient_no_macros`` was added to the
# problem codes afterwards.
_TS_UNIONS: dict[tuple[str, str], list[Any]] = {
    ("ImportOutcomeOut", "status"): [
        "imported", "unverified_needs_review", "paste_needed", "no_recipe_in_text",
        "no_recipe_on_page", "robots_disallowed", "site_refused", "not_found",
        "timeout", "duplicate", "invalid_link",
    ],
    ("ImportOutcomeOut", "verification"): ["verified", "unverified"],
    ("ImportSourceOut", "kind"): [
        "website", "instagram", "facebook", "threads", "tiktok", "pinterest",
        "youtube", "text",
    ],
    ("ImportProblemOut", "code"): [
        "no_name", "no_ingredients", "ingredient_no_food", "ingredient_no_amount",
        "unresolved_lines", "no_instructions", "ingredient_no_macros",
    ],
    ("ShareLinkOut", "kind"): ["recipe", "grocery_list"],
    ("RecipeLineOut", "change"): ["amount", "food", "add"],
    ("VariantChangeOut", "action"): ["remove", "amount", "food", "add"],
    ("AlignKeptOut", "action"): ["remove", "amount", "food", "add"],
    ("ShareDocumentOut", "version"): [1],
}  # fmt: skip


@functools.cache
def _openapi() -> dict[str, Any]:
    return create_app(make_settings()).openapi()


def _schemas() -> dict[str, Any]:
    return _openapi()["components"]["schemas"]


def _enum(spec: dict[str, Any], schemas: dict[str, Any]) -> list[Any] | None:
    """The closed set a property allows, through ``$ref``, ``anyOf`` and ``const``
    (a null branch is left out)."""
    if "$ref" in spec:
        return _enum(schemas[spec["$ref"].rsplit("/", 1)[1]], schemas)
    if "enum" in spec:
        return list(spec["enum"])
    if "const" in spec:
        return [spec["const"]]
    if "anyOf" in spec:
        branches = [b for b in spec["anyOf"] if b.get("type") != "null"]
        found = [_enum(b, schemas) for b in branches]
        if all(f is not None for f in found):
            return [v for f in found for v in f or []]
    return None


@pytest.mark.parametrize(("model", "field"), list(_TS_UNIONS))
def test_a_closed_set_in_typescript_is_a_closed_set_in_the_contract(
    model: str, field: str
) -> None:
    schemas = _schemas()
    allowed = _enum(schemas[model]["properties"][field], schemas)
    assert allowed is not None, f"{model}.{field} is an open string"
    assert sorted(map(str, allowed)) == sorted(map(str, _TS_UNIONS[(model, field)]))


_UNRESOLVED_LINES = "/api/v1/recipes/recipes/{recipe_id}/unresolved-lines"


def test_the_routes_and_the_body_that_settle_a_line_call_it_an_unresolved_import_line() -> (
    None
):
    """A line the check could not place is "unresolved" whether it could be read or
    not: "unreadable" would say a line that was read was not."""
    paths = _openapi()["paths"]
    resolve = paths[f"{_UNRESOLVED_LINES}/resolve"]["post"]["summary"]
    drop = paths[f"{_UNRESOLVED_LINES}/drop"]["post"]["summary"]
    body = _schemas()["UnresolvedLineResolve"]["description"]
    assert "unresolved import line" in resolve
    assert "unresolved import line" in drop
    assert "unresolved import line" in body
    assert "unreadable" not in f"{resolve} {drop} {body}"
