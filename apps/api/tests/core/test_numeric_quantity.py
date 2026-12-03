# ruff: noqa: RUF001 - the package's own unicode inputs
"""``core/numeric_quantity`` answers as the npm ``numeric-quantity`` 3.3.9 does: a
differential test runs both on recorded and generated inputs."""

import json
import math
import random
from typing import Any

from foodable_api.core.numeric_quantity import (
    Options,
    is_numeric_quantity,
    normalize_digits,
    numeric_quantity,
    parse_roman_numerals,
)
from tests.support.bun_eval import bun_eval

_NQ = """
const path = await import("node:path");
const pi = Bun.resolveSync("parse-ingredient", server);
const nq = await import(Bun.resolveSync("numeric-quantity", path.dirname(pi)));
const show = (v) => typeof v === "bigint" ? `big:${v}` : Object.is(v, -0) ? "-0" : String(v);
return input.map(([text, opts]) => show(nq.numericQuantity(text, opts)));
"""

RECORDED = [
    "1", "1.5", "1 1/2", "1-1/2", "1/2", " 1/2 ", "½", "1½", "1 ½", "¼", "⅟4", "⅞",
    "2 / 3", "-2 1/3", "+1", "1e3", "1.5e-3", "1,000", "1_000", "1,,000", ".5",
    "0.333", "1/3", "2/3", "1/0", "0/0", "10/3", "", " ", "abc", "1abc", "1 2/3 xyz",
    "1.", "1/", "1..2", "١٢٣", "١.٥", "१२", "１２", "²/₃", "1²/₃", "1 ²⁄₃", "3⁄4",
    "12345678901234567890", "1e400", "1e-400", "123.4567", "0.0005", "0.0015",
    "999999999999999999.9999", "1 1", "1\n", "1\n2", " 1 ", "﻿2",
    "XII", "iv", "Ⅻ", "MMMCMXCIX", "MMMM", "-", "+", "e3", "1e", "1E+2", "007",
    "1/2/3", "1 1/2/3", "3 3/4", "2–3", "1_", "_1", "1,", ",1", "1 , 000",
]  # fmt: skip

_OPTIONS: list[dict[str, Any]] = [
    {},
    {"romanNumerals": True},
    {"allowTrailingInvalid": True},
    {"round": False},
    {"round": 1},
    {"decimalSeparator": ","},
    {"bigIntOnOverflow": True},
    {"allowCurrency": True},
    {"percentage": True},
    {"percentage": "number"},
]

_CHARS = [*"0123456789 ./-,_eE+½¼¾⅓⅔⅛⁄²³¹₂/xIVX%$€", " ", "\t", "١", "٣"]


def _py_options(raw: dict[str, Any]) -> Options:
    return Options(
        round=raw.get("round", 3),  # pyright: ignore[reportArgumentType]
        allow_trailing_invalid=bool(raw.get("allowTrailingInvalid", False)),
        roman_numerals=bool(raw.get("romanNumerals", False)),
        big_int_on_overflow=bool(raw.get("bigIntOnOverflow", False)),
        decimal_separator=raw.get("decimalSeparator", "."),  # pyright: ignore[reportArgumentType]
        allow_currency=bool(raw.get("allowCurrency", False)),
        percentage=raw.get("percentage", False),  # pyright: ignore[reportArgumentType]
    )


def _show(value: object) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        return f"big:{value}"
    assert isinstance(value, float)
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    if value == 0.0 and math.copysign(1, value) < 0:
        return "-0"
    from foodable_api.core.js_number import number_to_string

    return number_to_string(value)


def _generated(seed: int, count: int) -> list[str]:
    rng = random.Random(seed)  # noqa: S311 - a repeatable corpus, not a secret
    return [
        "".join(rng.choice(_CHARS) for _ in range(rng.randint(1, 9)))
        for _ in range(count)
    ]


def test_numbers_are_read_as_numeric_quantity_reads_them() -> None:
    cases = [
        (text, opts) for text in RECORDED + _generated(7, 600) for opts in _OPTIONS
    ]
    js = bun_eval(_NQ, cases)
    py = [_show(numeric_quantity(text, _py_options(opts))) for text, opts in cases]
    diffs = [
        (text, opts, a, b)
        for (text, opts), a, b in zip(cases, js, py, strict=True)
        if a != b
    ]
    assert diffs == [], json.dumps(diffs[:20], ensure_ascii=False)


def test_a_mixed_number_and_a_vulgar_fraction() -> None:
    assert numeric_quantity("1 1/2") == 1.5
    assert numeric_quantity("1½") == 1.5
    assert numeric_quantity("2/3") == 0.667
    assert math.isnan(numeric_quantity("1 cup"))  # pyright: ignore[reportArgumentType]
    assert numeric_quantity("1 cup", Options(allow_trailing_invalid=True)) == 1


def test_roman_numerals_only_when_asked() -> None:
    assert math.isnan(numeric_quantity("XII"))  # pyright: ignore[reportArgumentType]
    assert numeric_quantity("XII", Options(roman_numerals=True)) == 12
    assert parse_roman_numerals("ⅿcmxcix") == 1999
    assert math.isnan(parse_roman_numerals("IIII"))


def test_other_scripts_digits_are_ascii_digits() -> None:
    assert normalize_digits("١٢٣ and １２") == "123 and 12"
    assert is_numeric_quantity("٣")
    assert not is_numeric_quantity("three")
