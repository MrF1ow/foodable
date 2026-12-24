"""Every ported tool takes each argument as the TS tool's zod takes it.

The goldens replay sees only the calls it recorded, and the recorded JSON schema says
``number`` for ``z.number()`` and ``z.coerce.number()`` alike, so a field the api reads
strictly where TS coerces (``"3"`` for an amount) passes the gate and refuses a call
that works today. This reads both sides' argument types: the zod objects from the TS
app's own ``registerTools``, the pydantic models from the api's registry.
"""

from typing import Annotated, Any

import annotated_types
from fastmcp import FastMCP
from pydantic import AfterValidator, Field, field_validator, model_validator

from foodable_api.core.js_text import PostgresText
from foodable_api.core.tool_context import ToolArgs
from foodable_api.core.zod import CoerceNumber, ZodString
from foodable_api.registry import DOMAINS
from tests.support.argument_kinds import (
    differences,
    model_argument_kinds,
    ts_argument_kinds,
)
from tests.support.parity_ported import PORTED

# Arguments the api added after the TS server was recorded (pre-logging): the TS
# tools never had them, so they are held out of the comparison and checked to be there.
API_ONLY_ARGUMENTS: dict[str, frozenset[str]] = {
    "delete_meal": frozenset({"scope"}),
    "log_meal": frozenset({"through"}),
    "log_recipe_portion": frozenset({"through"}),
}

# Values the api stopped taking since the TS server was recorded: an estimate is a
# typed number, so ``manual``. Each is held out of the TS side and checked to be there.
REFUSED_VALUES: dict[str, dict[str, frozenset[str]]] = {
    "upsert_food": {"nutrition_source": frozenset({"estimate"})},
}

# Fields the api caps tighter than the TS server was recorded: a meal's recipe items
# take at most 999 portions, as a recipe log does. Only that one added cap is
# allowed; any other difference on the field still fails.
CAPPED_AT_999: frozenset[str] = frozenset(
    {"log_meal.items[].portions", "update_meal.items[].portions"}
)


def _only_the_999_cap(line: str) -> bool:
    where, _, kinds = line.partition(": TS ")
    ts, _, api = kinds.partition(" != api ")
    return where in CAPPED_AT_999 and "'le'" not in ts and "'le': 999" in api


async def _api_kinds() -> dict[str, dict[str, Any]]:
    mcp = FastMCP("kinds")
    for domain in DOMAINS:
        if domain.register_tools is not None:
            domain.register_tools(mcp)
    return {
        tool.name: model_argument_kinds(tool._arguments)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownArgumentType]
        for tool in await mcp.list_tools(run_middleware=False)
        if tool.name in PORTED
    }


async def test_every_ported_tool_takes_its_arguments_as_the_typescript_tool_does() -> (
    None
):
    api = await _api_kinds()
    ts = ts_argument_kinds(sorted(PORTED))
    assert sorted(api) == sorted(PORTED)
    found: list[str] = []
    for tool in sorted(PORTED):
        fields = ts[tool]
        assert fields is not None, f"{tool} is not registered by the TS app"
        for field, gone in REFUSED_VALUES.get(tool, {}).items():
            values = list(fields[field]["values"])
            assert gone <= set(values), f"{tool}.{field} no longer lists {gone}"
            fields = {
                **fields,
                field: {
                    **fields[field],
                    "values": [v for v in values if v not in gone],
                },
            }
        added = API_ONLY_ARGUMENTS.get(tool, frozenset())
        assert added <= api[tool].keys(), (
            f"{tool} lost {sorted(added - api[tool].keys())}"
        )
        kept = {k: v for k, v in api[tool].items() if k not in added}
        found.extend(
            f"{tool}.{line}"
            for line in differences(fields, kept)
            if not _only_the_999_cap(f"{tool}.{line}")
        )
    assert found == [], "\n".join(found)


def test_the_reader_tells_a_coerced_number_from_a_strict_one() -> None:
    """The reader itself: a strict field where zod coerces is a difference."""
    ts = {"amount": {"type": "number", "coerce": True, "int": False}}
    api = {"amount": {"type": "number", "coerce": False, "int": False}}
    assert differences(ts, api) == [
        "amount: TS {'type': 'number', 'coerce': True, 'int': False} "
        "!= api {'type': 'number', 'coerce': False, 'int': False}"
    ]


class _Strict(ToolArgs):
    """An api model stricter than TS in each way pydantic allows."""

    name: Annotated[str, ZodString(), Field(max_length=40)]
    amount: Annotated[float, CoerceNumber(), annotated_types.Ge(0)]
    note: Annotated[str, ZodString(), AfterValidator(lambda v: v)]
    unit: Annotated[str, ZodString()]
    count: Annotated[float, CoerceNumber(int=True)]

    @field_validator("unit")
    @classmethod
    def _known_unit(cls, value: str) -> str:
        return value

    @model_validator(mode="after")
    def _together(self) -> _Strict:
        return self


def test_the_reader_sees_a_bound_or_validator_stricter_than_typescript() -> None:
    """A pydantic ``Field`` bound, an ``annotated_types`` bound, an ``Annotated``
    validator, a field validator and a model validator are each a difference; the
    field TS takes the same way is not."""
    ts = {
        "name": {"type": "string"},
        "amount": {"type": "number", "coerce": True, "int": False},
        "note": {"type": "string"},
        "unit": {"type": "string"},
        "count": {"type": "number", "coerce": True, "int": True},
    }
    found = differences(ts, model_argument_kinds(_Strict))
    assert [line.split(":")[0] for line in found] == [
        "(model)",
        "amount",
        "name",
        "note",
        "unit",
    ], found
    assert "'max': 40" in found[2]
    assert "'ge': 0" in found[1]


def test_the_reader_lets_the_core_s_postgres_text_through() -> None:
    """``PostgresText`` refuses what Postgres refuses (a NUL), which TS's write
    refuses too, so it is not stricter."""

    class Note(ToolArgs):
        text: Annotated[PostgresText, ZodString()]

    assert differences({"text": {"type": "string"}}, model_argument_kinds(Note)) == []


def test_the_reader_sees_an_array_s_own_bounds_on_both_sides() -> None:
    """zod's ``z.array(…).min(1)`` is a bound like a string's: a port that drops it
    differs, and one that keeps it does not."""
    ts = ts_argument_kinds(["put_away_grocery_lines"])["put_away_grocery_lines"]
    assert ts is not None
    line_ids = ts["line_ids"]
    assert line_ids["min"] == 1, line_ids

    class Loose(ToolArgs):
        line_ids: list[Annotated[str, ZodString()]]

    class Kept(ToolArgs):
        line_ids: list[Annotated[str, ZodString()]] = Field(min_length=1)

    assert differences({"line_ids": line_ids}, model_argument_kinds(Kept)) == []
    assert differences({"line_ids": line_ids}, model_argument_kinds(Loose)) != []


def test_the_reader_sees_a_validator_on_every_field_and_a_validation_alias() -> None:
    """``field_validator("*")`` runs on every field, and pydantic reads a
    ``validation_alias`` in place of the field's name: each is a difference."""

    class Starred(ToolArgs):
        name: Annotated[str, ZodString()]

        @field_validator("*")
        @classmethod
        def _every(cls, value: str) -> str:
            return value

    class Renamed(ToolArgs):
        name: Annotated[str, ZodString()] = Field(validation_alias="nom")

    plain = {"name": {"type": "string"}}
    assert differences(plain, model_argument_kinds(Starred)) == [
        "name: TS {'type': 'string'} != api "
        "{'type': 'string', 'check:validator:_every': True}"
    ]
    assert [line.split(":")[0] for line in differences(plain, model_argument_kinds(Renamed))] == ["name", "nom"]  # fmt: skip
