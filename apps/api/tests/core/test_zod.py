"""``core/zod`` takes and refuses what the TS app's zod takes and refuses, in zod's
words, checked against the app's own zod over a generated corpus."""

from typing import Any

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic_core import PydanticCustomError, from_json

from foodable_api.core.zod import (
    INT4_MAX,
    Boolean,
    CoerceNumber,
    ZodNumber,
    ZodString,
    ZodUuid,
)
from tests.support.bun_eval import bun_eval

# The z.coerce.number() chains the P7 tools and routes use, and two more.
CHAINS: list[tuple[str, CoerceNumber]] = [
    ("z.coerce.number()", CoerceNumber()),
    ("z.coerce.number().positive()", CoerceNumber(gt=0)),
    ("z.coerce.number().int().positive()", CoerceNumber(int=True, gt=0)),
    (
        f"z.coerce.number().int().positive().max({INT4_MAX})",
        CoerceNumber(int=True, gt=0, le=INT4_MAX),
    ),
    ("z.coerce.number().int().min(1).max(500)", CoerceNumber(int=True, ge=1, le=500)),
    ("z.coerce.number().gt(-1.5).lt(2.5)", CoerceNumber(gt=-1.5, lt=2.5)),
]

VALUES: list[Any] = [
    0, 1, -1, 2.5, 0.1, 1e21, 1e308, -1e308, 2**53, 2**53 + 2, -(2**53) - 2, 10**400,
    2_147_483_647, 2_147_483_648, 500, 501, None, True, False, [], [7], [2.5], [1, 2],
    {}, "", " ", "7", " 7 ", "1e3", "0x10", "0b11", "0o17", "1_000", "Infinity",
    "-Infinity", "NaN", "abc", "2.5", "-0", "\u00a0 12 \ufeff", "1e400",
]  # fmt: skip


def _issues(chain: CoerceNumber, value: Any) -> tuple[Any, list[str]]:
    try:
        out = chain.check(value)
    except PydanticCustomError as error:
        context = error.context or {}
        return None, list(context["issues"])
    return out, []


def test_coerce_number_takes_and_refuses_what_zod_does() -> None:
    got = bun_eval(
        """const { z } = await import("zod");
        return input.chains.map((chain) => {
            const schema = new Function("z", `return ${chain}`)(z);
            return input.values.map((v) => {
                const r = schema.safeParse(v);
                return r.success ? [r.data, []] : [null, r.error.issues.map((i) => i.message)];
            });
        });""",
        {"chains": [c for c, _ in CHAINS], "values": VALUES},
    )
    mine = [[list(_issues(chain, v)) for v in VALUES] for _, chain in CHAINS]
    wrong = [
        (name, VALUES[i], m, g)
        for (name, _), mine_row, got_row in zip(CHAINS, mine, got, strict=True)
        for i, (m, g) in enumerate(zip(mine_row, got_row, strict=True))
        if m != g
    ]
    assert wrong == []


class _Switch(BaseModel):
    enabled: Boolean


@pytest.mark.parametrize("value", [True, False, "true", "false", 0, 1, None, [], "on"])
def test_boolean_takes_true_and_false_only_as_zod_does(value: Any) -> None:
    got = bun_eval(
        """const { z } = await import("zod");
        const r = z.boolean().safeParse(input);
        return r.success ? [r.data, null] : [null, r.error.issues[0].message];""",
        value,
    )
    try:
        mine = [_Switch.model_validate({"enabled": value}).enabled, None]
    except ValueError as error:
        mine = [None, str(error).split("\n")[2].strip().split(" [")[0]]
    assert mine == got


class _Weekday(BaseModel):
    day: ZodNumber


@pytest.mark.parametrize("value", [3, 2.5, -0.0, 1e300, "5", True, None, [], {}])
def test_number_takes_json_numbers_only_as_zod_does(value: Any) -> None:
    got = bun_eval(
        """const { z } = await import("zod");
        const r = z.number().safeParse(input);
        return r.success ? [r.data, null] : [null, r.error.issues[0].message];""",
        value,
    )
    try:
        mine = [_Weekday.model_validate({"day": value}).day, None]
    except ValueError as error:
        mine = [None, str(error).split("\n")[2].strip().split(" [")[0]]
    assert mine == got
    if value == 3:
        # Kept as it came: an int stays an int (a stored weekday is JSON's 3, not 3.0).
        assert isinstance(_Weekday.model_validate({"day": 3}).day, int)


@pytest.mark.parametrize("name", ["Infinity", "-Infinity", "NaN"])
def test_number_refuses_the_non_finite_values_python_s_json_lets_through(
    name: str,
) -> None:
    # Python's JSON parsers read 1e400 as inf and take a bare NaN; JavaScript reads
    # 1e400 as Infinity too, and z.number() refuses it.
    got = bun_eval(
        """const { z } = await import("zod");
        const r = z.number().safeParse(Number(input));
        return r.success ? [String(r.data), null] : [null, r.error.issues[0].message];""",
        name,
    )
    try:
        mine = [str(_Weekday.model_validate({"day": float(name)}).day), None]
    except ValueError as error:
        mine = [None, str(error).split("\n")[2].strip().split(" [")[0]]
    assert mine == got
    assert got[1] == f"Invalid input: expected number, received {name}"


@pytest.mark.parametrize("sign", ["", "-"])
def test_number_refuses_an_integer_literal_beyond_double_range_as_infinity(
    sign: str,
) -> None:
    # The transport reads a 401-digit literal as a Python int; JSON.parse reads it as
    # Infinity, which z.number() refuses.
    text = f'{{"day":{sign}1{"0" * 400}}}'
    got = bun_eval(
        """const { z } = await import("zod");
        const r = z.number().safeParse(JSON.parse(input).day);
        return r.success ? [String(r.data), null] : [null, r.error.issues[0].message];""",
        text,
    )
    try:
        mine = [str(_Weekday.model_validate(from_json(text)).day), None]
    except ValueError as error:
        mine = [None, str(error).split("\n")[2].strip().split(" [")[0]]
    assert mine == got
    assert got[1] == f"Invalid input: expected number, received {sign}Infinity"


# The z.string() chains the P7 tool arguments use, and one more.
STRINGS: list[tuple[str, ZodString]] = [
    ("z.string().min(1)", ZodString(min=1)),
    ("z.string().min(1).max(255)", ZodString(min=1, max=255)),
    ("z.string().min(2).max(3)", ZodString(min=2, max=3)),
]
TEXTS: list[Any] = [
    "", "a", "ab", "abc", "abcd", "\ud800", "a\ud800", "\udc00\ud800", "\U0001f355",
    "a\U0001f355", "\U0001f355\U0001f355", "\U0001f355" * 128, "x" * 255, "x" * 256,
    None, 5, True, [], ["a"], {},
]  # fmt: skip


def test_a_string_is_taken_and_refused_as_zod_does_lone_surrogates_and_all() -> None:
    got = bun_eval(
        """const { z } = await import("zod");
        return input.chains.map((chain) => {
            const schema = new Function("z", `return ${chain}`)(z);
            return input.values.map((v) => {
                const r = schema.safeParse(v);
                return r.success ? [r.data, []] : [null, r.error.issues.map((i) => i.message)];
            });
        });""",
        {"chains": [c for c, _ in STRINGS], "values": TEXTS},
    )
    mine = [[list(_issues(chain, v)) for v in TEXTS] for _, chain in STRINGS]  # pyright: ignore[reportArgumentType]
    assert mine == got


UUID = "123e4567-e89b-42d3-a456-426614174000"
UUID_TEXTS: list[Any] = [
    UUID, UUID.upper(), f"{UUID}\n", f"{UUID}\r\n", f"{UUID}\r", f"\n{UUID}",
    f"{UUID} ", f" {UUID}", f"{UUID}\u2028", f"{UUID}x",
    "00000000-0000-0000-0000-000000000000", "00000000-0000-0000-0000-000000000000\n",
    "ffffffff-ffff-ffff-ffff-ffffffffffff\n", "123e4567-e89b-92d3-a456-426614174000",
    "", "\n", None, 5,
]  # fmt: skip


def test_a_uuid_with_a_trailing_newline_is_refused_as_zod_refuses_it() -> None:
    got = bun_eval(
        """const { z } = await import("zod");
        return input.map((v) => {
            const r = z.uuid().safeParse(v);
            return r.success ? [r.data, []] : [null, r.error.issues.map((i) => i.message)];
        });""",
        UUID_TEXTS,
    )
    adapter = TypeAdapter(ZodUuid)

    def mine(value: Any) -> list[Any]:
        try:
            return [adapter.validate_python(value), []]
        except ValidationError as error:
            return [None, list(error.errors()[0]["ctx"]["issues"])]  # pyright: ignore[reportTypedDictNotRequiredAccess]

    assert [mine(v) for v in UUID_TEXTS] == got
