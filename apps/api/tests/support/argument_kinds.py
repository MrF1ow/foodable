"""The kind of every argument a tool takes, read from the TS app's zod and from the
api's pydantic model, in one shape, so a test can hold the two to each other.

The recorded JSON schema cannot tell ``z.coerce.number()`` from ``z.number()`` (both
are ``{"type": "number"}``), so a goldens replay that never sends a string number
does not see the difference. This reads the zod objects themselves, from the real
tool registration (``registerTools``), and the pydantic models the api registers.

A kind is a dict:

* ``optional`` (may be left out), ``nullable`` (takes JSON ``null`` as null), and
  ``default`` when one is set;
* ``type``: ``number`` (with ``coerce``, ``int``, ``gt``, ``ge``, ``lt``, ``le``),
  ``string`` (with ``min``, ``max``, ``format``), ``boolean``, ``enum`` (with its sorted
  ``values``), ``array`` (with its ``item`` kind), ``object`` (with its ``fields``), or
  what the reader did not know (``unknown:<name>``), which then differs.

On the api side a pydantic bound (``Field(max_length=…)``, an ``annotated_types``
``Gt``/``Ge``/``Lt``/``Le``/``MinLen``/``MaxLen``) adds the same keys a zod check does,
and anything else that can refuse a value (a validator in ``Annotated``, a
``field_validator``, any other constraint) adds a ``check:<name>`` key no zod kind
has, so it differs. A ``model_validator`` is a ``(model)`` entry. The core's own
(``ToolArgs``'s null rule, ``PostgresText``) refuse only what TS refuses too.
"""

import types
from collections.abc import Callable
from typing import (
    Annotated,
    Any,
    Literal,
    TypeAliasType,
    Union,
    cast,
    get_args,
    get_origin,
)

import annotated_types
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    PlainValidator,
    WrapValidator,
)
from pydantic.fields import FieldInfo

from foodable_api.core.js_text import postgres_text
from foodable_api.core.tool_context import ToolArgs
from foodable_api.core.zod import CoerceNumber, ZodString
from tests.support.bun_eval import bun_eval

# The zod reader: the tools a user token is given (a person's token: ``user_id`` is
# optional, as the api's models have it; the household token's ``required`` list is
# enforced from the recorded schema on top, ``core/mcp``).
_TS_KINDS = """
const { McpServer } = await import("@modelcontextprotocol/server");
const { registerTools } = await import(server + "/src/mcp/server.ts");
const { defaultViewerFlags } = await import(server + "/src/viewer-flags.ts");
const mcp = new McpServer({ name: "kinds", version: "0" }, { capabilities: { tools: {}, resources: {} } });
const auth = { kind: "user", userId: "u1" };
// Every flag on, so a flag-gated tool (create_share_link) is registered too.
const allOn = Object.fromEntries(
    Object.entries(defaultViewerFlags(auth)).map(([k, v]) => [k, typeof v === "boolean" ? true : v]),
);
registerTools(mcp, auth, true, null, undefined, "http://localhost", true, allOn);
const registered = mcp._registeredTools;
const kind = (schema) => {
    const def = schema._zod.def;
    switch (def.type) {
        case "optional":
            return { ...kind(def.innerType), optional: true };
        case "nullable":
            return { ...kind(def.innerType), nullable: true };
        case "default": {
            const value = typeof def.defaultValue === "function" ? def.defaultValue() : def.defaultValue;
            return { ...kind(def.innerType), optional: true, default: value };
        }
        case "number": {
            const out = { type: "number", coerce: def.coerce === true, int: false };
            for (const check of def.checks ?? []) {
                const c = check._zod.def;
                if (c.check === "number_format") out.int = true;
                else if (c.check === "greater_than") out[c.inclusive ? "ge" : "gt"] = c.value;
                else if (c.check === "less_than") out[c.inclusive ? "le" : "lt"] = c.value;
                else out["check:" + c.check] = true;
            }
            return out;
        }
        case "string": {
            const out = { type: "string" };
            if (def.coerce) out.coerce = true;
            if (def.format) out.format = def.format;
            for (const check of def.checks ?? []) {
                const c = check._zod.def;
                if (c.check === "min_length") out.min = c.minimum;
                else if (c.check === "max_length") out.max = c.maximum;
                // z.uuid() and the other formats are a string_format check.
                else if (c.check === "string_format") out.format = c.format;
                else out["check:" + c.check] = true;
            }
            return out;
        }
        case "boolean":
            return { type: "boolean" };
        case "enum":
            return { type: "enum", values: Object.values(def.entries).sort() };
        case "literal":
            return { type: "enum", values: [...def.values].sort() };
        case "array": {
            const out = { type: "array", item: kind(def.element) };
            for (const check of def.checks ?? []) {
                const c = check._zod.def;
                if (c.check === "min_length") out.min = c.minimum;
                else if (c.check === "max_length") out.max = c.maximum;
                else if (c.check === "length_equals") { out.min = c.length; out.max = c.length; }
                else out["check:" + c.check] = true;
            }
            return out;
        }
        case "object":
            return { type: "object", fields: fields(schema) };
        case "record":
            return { type: "record", key: kind(def.keyType), value: kind(def.valueType) };
        case "pipe":
            // z.preprocess(fn, schema): what runs first, then the schema.
            return { type: "pipe", in: kind(def.in), out: kind(def.out) };
        case "transform":
            return { type: "transform" };
        case "union":
            return { type: "union", options: def.options.map(kind) };
        default:
            return { type: "unknown:" + def.type };
    }
};
// A tool registered without an input schema takes no arguments.
const fields = (object) =>
    object === undefined
        ? {}
        : Object.fromEntries(Object.entries(object._zod.def.shape).map(([name, s]) => [name, kind(s)]));
return Object.fromEntries(
    input.tools.map((name) => [name, registered[name] ? fields(registered[name].inputSchema) : null]),
);
"""


def ts_argument_kinds(tools: list[str]) -> dict[str, dict[str, Any] | None]:
    """Each tool's arguments, by name, as the TS app's zod takes them (``None`` for a
    tool the TS app does not register)."""
    return bun_eval(_TS_KINDS, {"tools": tools})


def _resolve(annotation: Any) -> Any:
    while isinstance(annotation, TypeAliasType):
        annotation = annotation.__value__
    return annotation


def _split(annotation: Any) -> tuple[Any, list[Any]]:
    """``Annotated[T, *meta]`` as ``(T, meta)``, aliases resolved."""
    annotation = _resolve(annotation)
    metadata: list[Any] = []
    while get_origin(annotation) is Annotated:
        inner, *meta = get_args(annotation)
        # A ``Field(...)`` inside the annotation (a union member's) is its constraints.
        meta = [
            part
            for m in meta
            for part in (m.metadata if isinstance(m, FieldInfo) else [m])
        ]
        metadata = [*meta, *metadata]
        annotation = _resolve(inner)
    return annotation, metadata


def _union_members(annotation: Any) -> list[Any] | None:
    if get_origin(annotation) in (Union, types.UnionType):
        return list(get_args(annotation))
    return None


# Validators that refuse only what TS refuses too: Postgres refuses a NUL in text, in
# TS's write as in the api's.
_SAME_AS_TS: frozenset[Callable[..., Any]] = frozenset({postgres_text})
_ZOD_MARKERS = ("CoerceNumber", "ZodString", "_Number", "_Uuid", "_Boolean")
_BOUNDS: dict[type, str] = {
    annotated_types.Gt: "gt",
    annotated_types.Ge: "ge",
    annotated_types.Lt: "lt",
    annotated_types.Le: "le",
}
_VALIDATORS = (AfterValidator, BeforeValidator, PlainValidator, WrapValidator)


def _validator_check(func: Callable[..., Any]) -> str | None:
    if func in _SAME_AS_TS:
        return None
    return f"check:validator:{getattr(func, '__name__', repr(func))}"


def _constraints(metadata: list[Any]) -> dict[str, Any]:
    """The keys the api's own bounds and validators add to a kind."""
    out: dict[str, Any] = {}
    for meta in metadata:
        name = getattr(meta, "__name__", type(meta).__name__)
        if name in _ZOD_MARKERS or hasattr(meta, "ZOD_PIPE_OUT"):
            continue
        if type(meta) in _BOUNDS:
            key = _BOUNDS[type(meta)]
            out[key] = getattr(meta, key)
        elif isinstance(meta, annotated_types.MinLen):
            out["min"] = meta.min_length
        elif isinstance(meta, annotated_types.MaxLen):
            out["max"] = meta.max_length
        elif isinstance(meta, _VALIDATORS):
            if (check := _validator_check(meta.func)) is not None:
                out[check] = True
        elif hasattr(meta, "__dict__") and vars(meta):
            # pydantic's general metadata (``pattern``, ``strict``, …) and the rest.
            attributes = cast("dict[str, Any]", vars(meta))
            for key, value in attributes.items():
                out[f"check:{key}"] = value
        else:
            out[f"check:{name}"] = True
    return out


def _base_kind(annotation: Any, metadata: list[Any]) -> dict[str, Any]:
    """The kind of a non-null type, ``metadata`` being the ``Annotated`` around it."""
    inner, more = _split(annotation)
    metadata = [*metadata, *more]
    return {**_plain_kind(inner, metadata), **_constraints(metadata)}


def _plain_kind(inner: Any, metadata: list[Any]) -> dict[str, Any]:
    """The zod-shaped kind the type and the zod markers make."""
    # ``z.union([...])``: each member, in order, as zod tries them.
    if (members := _union_members(inner)) is not None and type(None) not in members:
        return {"type": "union", "options": [_base_kind(m, []) for m in members]}
    for meta in metadata:
        # ``z.preprocess(fn, schema)``: a function first, then ``ZOD_PIPE_OUT``.
        if (out_marker := getattr(meta, "ZOD_PIPE_OUT", None)) is not None:
            return {
                "type": "pipe",
                "in": {"type": "transform"},
                "out": _plain_kind(inner, [out_marker]),
            }
    for meta in metadata:
        if isinstance(meta, CoerceNumber):
            out: dict[str, Any] = {"type": "number", "coerce": True, "int": meta.int}
            for key in ("gt", "ge", "lt", "le"):
                if (value := getattr(meta, key)) is not None:
                    out[key] = value
            return out
    names = {getattr(m, "__name__", type(m).__name__) for m in metadata}
    if "_Number" in names:
        return {"type": "number", "coerce": False, "int": False}
    if "_Uuid" in names:
        return {"type": "string", "format": "uuid"}
    if "_Boolean" in names:
        return {"type": "boolean"}
    for meta in metadata:
        if isinstance(meta, ZodString):
            out = {"type": "string"}
            if meta.min is not None:
                out["min"] = meta.min
            if meta.max is not None:
                out["max"] = meta.max
            if meta.trim:
                # zod's ``.trim()`` is an ``overwrite`` check.
                out["check:overwrite"] = True
            return out
    if inner is str:
        return {"type": "string"}
    if get_origin(inner) is Literal:
        return {"type": "enum", "values": sorted(get_args(inner))}
    if get_origin(inner) is list:
        (item,) = get_args(inner)
        return {"type": "array", "item": _field_kind(item, [], nullable_ok=True)}
    if get_origin(inner) is dict:
        key, value = get_args(inner)
        return {
            "type": "record",
            "key": _field_kind(key, [], nullable_ok=True),
            "value": _field_kind(value, [], nullable_ok=True),
        }
    if isinstance(inner, type) and issubclass(inner, BaseModel):
        return {"type": "object", "fields": model_argument_kinds(inner)}
    # A plain int, float or bool is pydantic's lax type, which no zod type matches.
    label = cast("object", inner)
    name: object = getattr(label, "__name__", label)
    return {"type": f"unknown:{name!s}"}


def _field_kind(
    annotation: Any, metadata: list[Any], *, nullable_ok: bool
) -> dict[str, Any]:
    """The kind of one value; ``nullable_ok`` is whether its model lets a JSON null
    through to the type (``core/tool_context.ToolArgs`` refuses it unless the field
    is in ``NULLABLE``)."""
    resolved, more = _split(annotation)
    metadata = [*metadata, *more]
    members = _union_members(resolved)
    if members is not None and type(None) in members:
        rest = [m for m in members if m is not type(None)]
        (only,) = rest
        coerce = any(isinstance(m, CoerceNumber) for m in metadata)
        base = _base_kind(only, metadata)
        # ``Annotated[float | None, CoerceNumber()]``: the coercion sees the null
        # (``Number(null)`` is 0), so it is not a nullable field.
        if not coerce and nullable_ok:
            base["nullable"] = True
        return base
    return _base_kind(resolved, metadata)


def model_argument_kinds(model: type[BaseModel]) -> dict[str, dict[str, Any]]:
    """Each argument of ``model``, by the name the caller sends, as it takes it."""
    nullable: frozenset[str] = getattr(model, "NULLABLE", None) or frozenset()
    refuses_null = hasattr(model, "_refuse_null")
    decorators = model.__pydantic_decorators__
    field_checks: dict[str, list[str]] = {}
    for decorator in decorators.field_validators.values():
        if (check := _validator_check(decorator.func)) is not None:
            # ``field_validator("*")`` runs on every field.
            names = decorator.info.fields
            if "*" in names:
                names = tuple(model.model_fields)
            for field_name in names:
                field_checks.setdefault(field_name, []).append(check)
    out: dict[str, dict[str, Any]] = {}
    for name, field in model.model_fields.items():
        kind = _field_kind(
            field.annotation,
            list(field.metadata),
            nullable_ok=not refuses_null or name in nullable,
        )
        for check in field_checks.get(name, []):
            kind[check] = True
        if not field.is_required():
            kind["optional"] = True
            if field.default is not None:
                kind["default"] = field.default
        # The name a caller sends: pydantic reads ``validation_alias`` first. An
        # ``AliasPath`` or ``AliasChoices`` is no single name, so it is shown as such.
        alias = field.validation_alias
        sent = alias if isinstance(alias, str) else field.alias or name
        if alias is not None and not isinstance(alias, str):
            kind["check:validation_alias"] = repr(alias)
        out[sent] = kind
    core_rules = set(ToolArgs.__pydantic_decorators__.model_validators)
    own_rules = sorted(set(decorators.model_validators) - core_rules)
    if own_rules:
        out["(model)"] = {"type": "validators", "names": own_rules}
    return out


def differences(ts: dict[str, Any], api: dict[str, Any], path: str = "") -> list[str]:
    """Where two argument maps disagree, one line per field."""
    out: list[str] = []
    for name in sorted(ts.keys() | api.keys()):
        where = f"{path}{name}"
        if name not in api:
            out.append(f"{where}: only in TS {ts[name]}")
            continue
        if name not in ts:
            out.append(f"{where}: only in the api {api[name]}")
            continue
        out.extend(_kind_differences(ts[name], api[name], where))
    return out


def _kind_differences(ts: dict[str, Any], api: dict[str, Any], where: str) -> list[str]:
    if ts.get("type") == "object" and api.get("type") == "object":
        own = [
            f"{where}: TS {_strip(ts)} != api {_strip(api)}"
            for _ in [0]
            if _strip(ts) != _strip(api)
        ]
        return own + differences(ts["fields"], api["fields"], f"{where}.")
    if ts.get("type") == "array" and api.get("type") == "array":
        own = [
            f"{where}: TS {_strip(ts)} != api {_strip(api)}"
            for _ in [0]
            if _strip(ts) != _strip(api)
        ]
        return own + _kind_differences(ts["item"], api["item"], f"{where}[]")
    if ts != api:
        return [f"{where}: TS {ts} != api {api}"]
    return []


def _strip(kind: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in kind.items() if k not in ("fields", "item")}
