"""zod's argument rules, as pydantic types: a value a TS tool takes, the api takes, and
one it refuses, the api refuses at the same path.

* ``CoerceNumber`` is ``z.coerce.number()`` and the checks chained after it: the value
  goes through JavaScript's ``Number()`` (``core/js_number``), so ``"1e3"``, ``"0x10"``,
  ``" 7 "``, ``[250]``, ``true`` and ``null`` (0) are numbers and ``"1_000"`` is NaN;
  then NaN and the infinities are refused, ``int`` refuses a fraction (and holds the
  value to the safe-integer range), and ``gt``, ``ge``, ``lt``, ``le`` are checked in
  that order. Each failing check is its own issue, in zod's words, as zod reports
  them: a wrong type or a fraction stops there, the range checks are all reported.
  An ``int`` field reads as a Python ``int``, any other as a ``float``.
* ``Boolean`` is ``z.boolean()``: ``true`` or ``false`` and nothing else (no ``"true"``,
  ``1`` or ``"on"``, which pydantic's lax bool takes).
* ``ZodString`` is ``z.string()`` with ``.min()`` and ``.max()``: lengths in code
  points, and a lone surrogate is a character like any other (pydantic's own length
  check refuses a string that holds one).

The issues a check raises are one pydantic error of type ``zod`` carrying them all;
``core/errors.pydantic_issues`` spreads it into one ``(path, message)`` per issue.
"""

import re
from dataclasses import dataclass
from types import UnionType
from typing import Annotated, Any, TypeAliasType, Union, cast, get_args, get_origin

from pydantic import GetCoreSchemaHandler, GetJsonSchemaHandler
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import PydanticCustomError, core_schema

from foodable_api.core.js_number import (
    MAX_SAFE_INTEGER,
    is_integer,
    number_to_string,
    to_number,
)
from foodable_api.core.js_text import js_trim

ZOD_ERROR = "zod"

# The largest Postgres ``integer``: a REST body bounds an int4 column with it.
INT4_MAX = 2_147_483_647


def zod_error(messages: list[str]) -> PydanticCustomError:
    """One pydantic error that stands for zod's ``messages`` at one path."""
    return PydanticCustomError(
        ZOD_ERROR, "{message}", {"message": messages[0], "issues": messages}
    )


# An explicit JSON null that a field refuses (``core/tool_context.ToolArgs``): no type
# accepts it, so it is refused at its own path, and named ``null`` as zod names it.
JSON_NULL: Any = object()


def _received(value: Any) -> str:
    """How zod names what it got (``received <x>``)."""
    if value is None or value is JSON_NULL:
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


@dataclass(frozen=True, slots=True)
class CoerceNumber:
    """``z.coerce.number()`` with ``.int()``, ``.gt()``/``.positive()``, ``.gte()``,
    ``.lt()``, ``.lte()`` after it."""

    int: bool = False
    gt: float | None = None
    ge: float | None = None
    lt: float | None = None
    le: float | None = None

    def check(self, raw: Any) -> float | int:
        value = to_number(raw)
        if (name := non_finite_name(value)) is not None:
            raise zod_error([f"Invalid input: expected number, received {name}"])
        issues: list[str] = []
        if self.int:
            if not is_integer(value):
                raise zod_error(["Invalid input: expected int, received number"])
            if value > MAX_SAFE_INTEGER:
                issues.append(f"Too big: expected int to be <={MAX_SAFE_INTEGER}")
            if value < -MAX_SAFE_INTEGER:
                issues.append(f"Too small: expected int to be >=-{MAX_SAFE_INTEGER}")
        if self.gt is not None and not value > self.gt:
            issues.append(
                f"Too small: expected number to be >{number_to_string(self.gt)}"
            )
        if self.ge is not None and not value >= self.ge:
            issues.append(
                f"Too small: expected number to be >={number_to_string(self.ge)}"
            )
        if self.lt is not None and not value < self.lt:
            issues.append(
                f"Too big: expected number to be <{number_to_string(self.lt)}"
            )
        if self.le is not None and not value <= self.le:
            issues.append(
                f"Too big: expected number to be <={number_to_string(self.le)}"
            )
        if issues:
            raise zod_error(issues)
        return int(value) if self.int else value

    def __get_pydantic_core_schema__(
        self, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        return core_schema.no_info_plain_validator_function(self.check)

    def __get_pydantic_json_schema__(
        self, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        out: JsonSchemaValue = {"type": "integer" if self.int else "number"}
        if self.gt is not None:
            out["exclusiveMinimum"] = self.gt
        if self.ge is not None:
            out["minimum"] = self.ge
        if self.lt is not None:
            out["exclusiveMaximum"] = self.lt
        if self.le is not None:
            out["maximum"] = self.le
        return out


def coerces(metadata: list[Any]) -> bool:
    """Whether a field's metadata makes it a ``z.coerce`` field (a JSON ``null`` is a
    value there: ``Number(null)`` is 0)."""
    return any(isinstance(m, CoerceNumber) for m in metadata)


def optional_coerce(annotation: Any) -> bool:
    """Whether ``annotation`` is ``X | None`` with ``X`` a ``z.coerce`` number: zod's
    ``z.coerce.number().optional()``, which reads a JSON ``null`` as 0 (only a left-out
    argument is ``undefined``)."""
    members = (
        get_args(annotation) if get_origin(annotation) in (Union, UnionType) else ()
    )
    if type(None) not in members:
        return False
    for member in members:
        while isinstance(member, TypeAliasType):
            member = member.__value__
        if get_origin(member) is Annotated and coerces(list(get_args(member)[1:])):
            return True
    return False


def _boolean(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    raise zod_error([f"Invalid input: expected boolean, received {_received(value)}"])


class _Boolean:
    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        return core_schema.no_info_plain_validator_function(_boolean)

    @classmethod
    def __get_pydantic_json_schema__(
        cls, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        return {"type": "boolean"}


type Boolean = Annotated[bool, _Boolean]
"""``z.boolean()``."""


def non_finite_name(value: float) -> str | None:
    """How zod names a non-finite number, or ``None`` for a finite one."""
    if value != value:
        return "NaN"
    if value in (float("inf"), float("-inf")):
        return "Infinity" if value > 0 else "-Infinity"
    return None


def _number(value: Any) -> float | int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise zod_error(
            [f"Invalid input: expected number, received {_received(value)}"]
        )
    # Python's JSON parsers read 1e400 as inf (so does JSON.parse) and take a bare NaN
    # (which /mcp refuses as invalid JSON first, ``core/http``); an integer literal
    # beyond double range stays an int here and is Infinity to JSON.parse. z.number()
    # refuses them all.
    if (name := non_finite_name(to_number(value))) is not None:
        raise zod_error([f"Invalid input: expected number, received {name}"])
    return value


class _Number:
    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        return core_schema.no_info_plain_validator_function(_number)

    @classmethod
    def __get_pydantic_json_schema__(
        cls, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        return {"type": "number"}


type ZodNumber = Annotated[float, _Number]
"""``z.number()``: a JSON number and nothing else (no ``"5"``, which pydantic's lax
float takes). The value is kept as it came, so ``3`` stays an ``int``."""


@dataclass(frozen=True, slots=True)
class ZodString:
    """``z.string()`` with ``.min()`` and ``.max()`` after it; ``trim`` is ``.trim()``
    before them (the checks and the value read the trimmed text)."""

    min: int | None = None
    max: int | None = None
    trim: bool = False

    def check(self, value: Any) -> str:
        issues: list[str] = []
        if self.trim and isinstance(value, str):
            value = js_trim(value)
        if not isinstance(value, str):
            issues.append(
                f"Invalid input: expected string, received {_received(value)}"
            )
            if not isinstance(value, list):
                raise zod_error(issues)
        # zod 4 measures a string in code points (a pair is one, a lone surrogate is
        # one), which is Python's len(); it runs the checks on anything with a length,
        # so an array is measured too.
        length = len(cast("str | list[Any]", value))
        kind, unit = ("string", "characters") if not issues else ("array", "items")
        if self.min is not None and length < self.min:
            issues.append(f"Too small: expected {kind} to have >={self.min} {unit}")
        if self.max is not None and length > self.max:
            issues.append(f"Too big: expected {kind} to have <={self.max} {unit}")
        if issues:
            raise zod_error(issues)
        return cast("str", value)

    def __get_pydantic_core_schema__(
        self, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        return core_schema.no_info_plain_validator_function(self.check)

    def __get_pydantic_json_schema__(
        self, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        out: JsonSchemaValue = {"type": "string"}
        if self.min is not None:
            out["minLength"] = self.min
        if self.max is not None:
            out["maxLength"] = self.max
        return out


_UUID = re.compile(
    r"^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}"
    r"-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000"
    r"|ffffffff-ffff-ffff-ffff-ffffffffffff)\Z"
)


def _uuid(value: Any) -> str:
    if not isinstance(value, str):
        raise zod_error(
            [f"Invalid input: expected string, received {_received(value)}"]
        )
    if not _UUID.match(value):
        raise zod_error(["Invalid UUID"])
    return value


class _Uuid:
    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        return core_schema.no_info_plain_validator_function(_uuid)

    @classmethod
    def __get_pydantic_json_schema__(
        cls, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        return {"type": "string", "format": "uuid"}


type ZodUuid = Annotated[str, _Uuid]
"""``z.uuid()``: zod 4's RFC 9562 pattern, plus the nil and max ids."""
