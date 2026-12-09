"""``core/js_number`` is JavaScript's ``Number()``, ``String(n)`` and ``Math.round``,
checked against Bun over a generated corpus."""

import itertools
import math
import random
import struct
from typing import Any

from foodable_api.core.js_number import (
    math_round,
    number_to_string,
    to_fixed,
    to_number,
)
from tests.support.bun_eval import bun_eval


def _strings() -> list[str]:
    signs = ["", "+", "-"]
    bodies = [
        "0", "1", "7", "007", "1.5", ".5", "5.", ".", "1e3", "1E3", "1e+3", "1e-3",
        "1e", "e3", "1.5e2", "1_000", "1,000", "0x10", "0X1f", "0x", "0xg", "0o17",
        "0O8", "0b11", "0b2", "Infinity", "infinity", "inf", "NaN", "1e400", "1e-400",
        "9007199254740993", "0x20000000000001", "123abc", "\u0661\u0662", "0.1", "1.7976931348623157e308",
        "5e-324", "00x10", "0x1.5", "1__0", "",
    ]  # fmt: skip
    pads = ["", " ", "\t", "\n", "\u00a0", "\ufeff", "\u2003", "\u3000", "\u200b"]
    out = [f"{p}{s}{b}{q}" for s, b in itertools.product(signs, bodies) for p, q in
           [("", ""), (pads[1], pads[1]), (pads[4], pads[2]), (pads[5], ""), (pads[8], "")]]  # fmt: skip
    return out + pads


def _values() -> list[Any]:
    return [None, True, False, 0, -0.0, 1, 2.5, 2**53 + 1, 10**400, [], [7], ["0x10"],
            [1, 2], [[3]], [None], {}, {"a": 1}, "", "  "]  # fmt: skip


def test_number_reads_a_value_as_javascript_s_number_does() -> None:
    values = [*_strings(), *_values()]
    got = bun_eval("return input.map((v) => String(Number(v)));", values)
    mine = [number_to_string(to_number(v)) for v in values]
    assert [(v, m) for v, m, g in zip(values, mine, got, strict=True) if m != g] == []


def _doubles() -> list[float]:
    rng = random.Random(20261202)  # noqa: S311 - a repeatable corpus, not a secret
    picked = [struct.unpack("<d", rng.randbytes(8))[0] for _ in range(4000)]
    edges = [
        10.0**k * m
        for k in range(-330, 310, 7)
        for m in (1, 1.5, 9.999999999999999, 123456789012345678)
    ]
    whole = [float(2**k + d) for k in range(50, 75) for d in (-1, 0, 1)]
    near = [1e21, 1e21 - 65536, 999999999999999900000.0, 1e-6, 1e-7, 0.000001234]
    return [x for x in [*picked, *edges, *whole, *near] if math.isfinite(x)]


def test_string_writes_a_number_as_javascript_s_string_does() -> None:
    numbers = _doubles()
    got = bun_eval("return input.map((n) => String(n));", numbers)
    mine = [number_to_string(n) for n in numbers]
    assert [(n, m) for n, m, g in zip(numbers, mine, got, strict=True) if m != g] == []
    assert [number_to_string(x) for x in (math.inf, -math.inf, math.nan, -0.0)] == [
        "Infinity",
        "-Infinity",
        "NaN",
        "0",
    ]


def test_math_round_rounds_as_javascript_s_does() -> None:
    numbers = [
        *(k / 2 for k in range(-21, 22)),
        *(k / 10 for k in range(-31, 32)),
        0.49999999999999994,
        -0.49999999999999994,
        4503599627370495.5,
        2.5e15 + 0.5,
        1e300,
    ]
    got = bun_eval("return input.map((n) => String(Math.round(n)));", numbers)
    assert [number_to_string(math_round(n)) for n in numbers] == got


def test_to_fixed_writes_a_number_from_1e21_up_as_javascript_s_string() -> None:
    numbers = [1e21, -1e21, 1.5e21, 1e22, 123456789e20, 9.999999999999999e20, 1e300]
    got = bun_eval("return input.map((n) => [n.toFixed(1), n.toFixed(0)]);", numbers)
    assert [[to_fixed(n, 1), to_fixed(n, 0)] for n in numbers] == got
