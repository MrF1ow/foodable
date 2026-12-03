# ruff: noqa: RUF001, RUF002 - the package's own unicode tables (numerals, dashes, fraction slash)
"""A port of the npm package ``numeric-quantity`` 3.3.9 (``dist/numeric-quantity.mjs``).

Copyright (c) Jake Boone. MIT License:

    Permission is hereby granted, free of charge, to any person obtaining a copy of
    this software and associated documentation files (the "Software"), to deal in the
    Software without restriction, including without limitation the rights to use,
    copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the
    Software, and to permit persons to whom the Software is furnished to do so,
    subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all
    copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS
    FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
    COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN
    AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION
    WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

The TS server reads recipe quantities through ``parse-ingredient``, which reads every
number through this package, so the api must read them the same way. The port keeps
the package's steps and names; where JavaScript and Python differ it keeps
JavaScript's answer:

- ``\\d`` is ASCII ``[0-9]`` and ``\\s`` is JavaScript's whitespace set, as in a JS
  regular expression; ``$`` is the end of the text (``\\Z``), never before a final
  line feed; ``.`` stops at all four JS line terminators;
- ``\\p{Nd}`` and ``\\p{Sc}`` come from ``unicodedata``;
- numbers are doubles, with ``parseInt``, ``Number`` and ``%`` as JavaScript has them.

A ``bigint`` answer (``big_int_on_overflow``) is a Python ``int``.
"""

import math
import re
import unicodedata
from dataclasses import dataclass, replace
from functools import cache
from typing import Literal

from foodable_api.core.js_text import JS_WHITESPACE, js_trim, unicode_class

NAN = float("nan")
MAX_SAFE_INTEGER = 2**53 - 1

# ---- constants

# Unicode decimal digit block start code points; each block holds 10 digits (0-9).
DECIMAL_DIGIT_BLOCK_STARTS = (
    48, 1632, 1776, 1984, 2406, 2534, 2662, 2790, 2918, 3046, 3174, 3302, 3430,
    3558, 3664, 3792, 3872, 4160, 4240, 6112, 6160, 6470, 6608, 6784, 6800, 6992,
    7088, 7232, 7248, 42528, 43216, 43264, 43472, 43504, 43600, 44016, 65296, 66720,
    68912, 68928, 69734, 69872, 69942, 70096, 70384, 70736, 70864, 71248, 71360,
    71376, 71386, 71472, 71904, 72016, 72688, 72784, 73040, 73120, 73184, 73552,
    90416, 92768, 92864, 93008, 93552, 118000, 120782, 120792, 120802, 120812,
    120822, 123200, 123632, 124144, 124401, 125264, 130032,
)  # fmt: skip

SUPER_SUB_DIGIT_TO_ASCII = {
    "⁰": "0", "¹": "1", "²": "2", "³": "3", "⁴": "4",
    "⁵": "5", "⁶": "6", "⁷": "7", "⁸": "8", "⁹": "9",
    "₀": "0", "₁": "1", "₂": "2", "₃": "3", "₄": "4",
    "₅": "5", "₆": "6", "₇": "7", "₈": "8", "₉": "9",
}  # fmt: skip

VULGAR_FRACTION_TO_ASCII = {
    "¼": "1/4", "½": "1/2", "¾": "3/4", "⅐": "1/7", "⅑": "1/9", "⅒": "1/10",
    "⅓": "1/3", "⅔": "2/3", "⅕": "1/5", "⅖": "2/5", "⅗": "3/5", "⅘": "4/5",
    "⅙": "1/6", "⅚": "5/6", "⅛": "1/8", "⅜": "3/8", "⅝": "5/8", "⅞": "7/8",
    "⅟": "1/",
}  # fmt: skip

ROMAN_NUMERAL_VALUES = {
    "MMM": 3000, "MM": 2000, "M": 1000, "CM": 900, "DCCC": 800, "DCC": 700,
    "DC": 600, "D": 500, "CD": 400, "CCC": 300, "CC": 200, "C": 100, "XC": 90,
    "LXXX": 80, "LXX": 70, "LX": 60, "L": 50, "XL": 40, "XXX": 30, "XX": 20,
    "XII": 12, "XI": 11, "X": 10, "IX": 9, "VIII": 8, "VII": 7, "VI": 6, "V": 5,
    "IV": 4, "III": 3, "II": 2, "I": 1,
}  # fmt: skip

ROMAN_NUMERAL_UNICODE_TO_ASCII = {
    "Ⅰ": "I", "Ⅱ": "II", "Ⅲ": "III", "Ⅳ": "IV", "Ⅴ": "V", "Ⅵ": "VI", "Ⅶ": "VII",
    "Ⅷ": "VIII", "Ⅸ": "IX", "Ⅹ": "X", "Ⅺ": "XI", "Ⅻ": "XII", "Ⅼ": "L", "Ⅽ": "C",
    "Ⅾ": "D", "Ⅿ": "M", "ⅰ": "I", "ⅱ": "II", "ⅲ": "III", "ⅳ": "IV", "ⅴ": "V",
    "ⅵ": "VI", "ⅶ": "VII", "ⅷ": "VIII", "ⅸ": "IX", "ⅹ": "X", "ⅺ": "XI",
    "ⅻ": "XII", "ⅼ": "L", "ⅽ": "C", "ⅾ": "D", "ⅿ": "M",
}  # fmt: skip

# A JS regular expression's ``\s`` (the same set with or without the u flag), as a
# character class body, and ``.`` without the s flag.
WS = re.escape(JS_WHITESPACE)
DOT = "[^\n\r  ]"
_D = "[0-9]"
_DIGITS = rf"{_D}(?:[,_]{_D}|{_D})*"

NUMERIC_SOURCE = (
    rf"^(?=[-+]?[{WS}]*\.{_D}|[-+]?[{WS}]*{_D})([-+])?[{WS}]*(?![{WS}])"
    rf"((?:{_DIGITS})?)"
    # JS rejects an iteration of ``(...)?`` that matches nothing, so the first
    # alternative's own ``?`` never lets group 3 be empty: here it is required.
    rf"(([eE][+-]?{_DIGITS})|\.{_DIGITS}([eE][+-]?{_DIGITS})?"
    rf"|([{WS}]+{_DIGITS}[{WS}]*(?![{WS}]))?[{WS}]*\/[{WS}]*{_DIGITS})?"
)
# ``numericRegex``: the whole text is one number.
NUMERIC_REGEX = re.compile(NUMERIC_SOURCE + r"\Z")
# ``numericRegexWithTrailingInvalid``: group 7 is whatever follows the number.
NUMERIC_REGEX_WITH_TRAILING_INVALID = re.compile(
    NUMERIC_SOURCE + rf"([{WS}]*[^.0-9/]{DOT}*)?"
)
ROMAN_NUMERAL_REGEX = re.compile(
    r"^(?=[MDCLXVI])(M{0,3})(C[MD]|D?C{0,3})(X[CL]|L?X{0,3})(I[XV]|V?I{0,3})\Z",
    re.IGNORECASE | re.ASCII,
)
_SUPER = "⁰¹²³⁴⁵⁶⁷⁸⁹"


def _is_nd(char: str) -> bool:
    return unicodedata.category(char) == "Nd"


def normalize_digits(text: str) -> str:
    """``normalizeDigits``: each non-ASCII decimal digit as its ASCII digit."""
    out: list[str] = []
    for char in text:
        code = ord(char)
        if code <= 57 or not _is_nd(char):
            out.append(char)
            continue
        lo, hi = 0, len(DECIMAL_DIGIT_BLOCK_STARTS) - 1
        while lo < hi:
            mid = (lo + hi + 1) >> 1
            if DECIMAL_DIGIT_BLOCK_STARTS[mid] <= code:
                lo = mid
            else:
                hi = mid - 1
        out.append(str(code - DECIMAL_DIGIT_BLOCK_STARTS[lo]))
    return "".join(out)


def parse_roman_numerals(roman: str) -> float:
    """``parseRomanNumerals``: 1 to 3999, or NaN."""
    normalized = "".join(ROMAN_NUMERAL_UNICODE_TO_ASCII.get(c, c) for c in roman)
    found = ROMAN_NUMERAL_REGEX.match(normalized.upper())
    if found is None:
        return NAN
    values = [ROMAN_NUMERAL_VALUES.get(g, 0) for g in found.groups()]
    return float(sum(values))  # js: int sum


# ---- options


@dataclass(frozen=True, slots=True)
class Options:
    """``NumericQuantityOptions``. ``round`` False is no rounding; ``percentage``
    True divides by 100, "number" strips the sign and keeps the number."""

    round: int | float | Literal[False] = 3
    allow_trailing_invalid: bool = False
    roman_numerals: bool = False
    big_int_on_overflow: bool = False
    decimal_separator: Literal[".", ","] = "."
    allow_currency: bool = False
    percentage: bool | Literal["decimal", "number"] = False
    verbose: bool = False


DEFAULT_OPTIONS = Options()


@dataclass(frozen=True, slots=True)
class Verbose:
    """The ``verbose`` answer; a field JS leaves off is None here."""

    value: float | int
    input: str
    currency_prefix: str | None = None
    currency_suffix: str | None = None
    percentage_suffix: bool | None = None
    trailing_invalid: str | None = None
    sign: str | None = None
    whole: float | None = None
    numerator: float | None = None
    denominator: float | None = None


# ---- JavaScript number helpers


def _parse_int(digits: str) -> float:
    """``parseInt`` of an unsigned ASCII digit run (possibly empty: NaN)."""
    if not digits:
        return NAN
    try:
        return float(int(digits))
    except OverflowError:
        return math.inf


def _number(text: str) -> float:
    """``Number(text)`` of a decimal literal the regex already took apart."""
    try:
        return float(text)
    except OverflowError:  # pragma: no cover - float() returns inf instead
        return math.inf


def _is_safe_integer(value: float) -> bool:
    return (
        math.isfinite(value) and value.is_integer() and abs(value) <= MAX_SAFE_INTEGER
    )


def _pow10(exp: int) -> float:
    """``10 ** exp`` as a double (JS never throws: it overflows to Infinity)."""
    try:
        return 10.0**exp
    except OverflowError:
        return math.inf


def _js_div(a: float, b: float) -> float:
    if b == 0:
        if a == 0 or math.isnan(a):
            return NAN
        return math.copysign(math.inf, a) * math.copysign(1.0, b)
    return a / b


MAX_EXACT_EXPONENT = 10_000
MAX_EXACT_POW10 = 22


def _split_decimal(group2: str) -> tuple[str, float]:
    """``splitDecimal``: the fraction digits and the exponent (Infinity past a
    double)."""
    exp_index = next((i for i, c in enumerate(group2) if c in "eE"), -1)
    fraction = (group2 if exp_index == -1 else group2[:exp_index])[1:]
    exponent = 0.0 if exp_index == -1 else _number(group2[exp_index + 1 :])
    return fraction, exponent


def _to_rounded_big_int(
    group1: str, group2: str | None, divide_by_100: bool
) -> int | None:
    """``toRoundedBigInt``: the half-up rounded value when it is past
    ``Number.MAX_SAFE_INTEGER``, else None."""
    denominator = 1
    if not group2:
        numerator = int(group1)
    elif group2[0] in ".eE":
        fraction, exponent = _split_decimal(group2)
        if not math.isfinite(exponent) or abs(exponent) > MAX_EXACT_EXPONENT:
            return None
        exp = int(exponent)
        numerator = int(f"{group1}{fraction}")
        if fraction:
            denominator = 10 ** len(fraction)
        if exp > 0:
            numerator *= 10**exp
        elif exp < 0:
            denominator *= 10**-exp
    elif re.match(rf"^[{WS}]*/", group2):
        numerator = int(group1)
        denominator = int(js_trim(group2.replace("/", "", 1)))
    else:
        n, d = group2.split("/")[:2]
        denominator = int(js_trim(d))
        numerator = int(group1) * denominator + int(js_trim(n))
    if divide_by_100:
        denominator *= 100
    if denominator == 0:
        return None
    rounded = (2 * numerator + denominator) // (2 * denominator)
    return rounded if rounded > MAX_SAFE_INTEGER else None


def _round_rational(
    numerator: str, denominator: str, exp10: float, places: int, div_exp: int
) -> float:
    """``roundRational``: ``numerator / denominator * 10 ** exp10`` rounded half-up
    to ``places`` decimals, then divided by ``10 ** div_exp``."""
    shift = exp10 + places
    out_exp = places + div_exp
    if out_exp <= MAX_EXACT_POW10 and shift <= MAX_EXACT_POW10 and shift >= -22:
        int_shift = int(shift)
        n = (
            _parse_int(numerator) * _pow10(int_shift)
            if shift > 0
            else _parse_int(numerator)
        )
        d = (
            _parse_int(denominator) * _pow10(-int_shift)
            if shift < 0
            else _parse_int(denominator)
        )
        if _is_safe_integer(n) and _is_safe_integer(d):
            rem = math.fmod(n, d)
            return ((n - rem) / d + (1 if 2 * rem >= d else 0)) / _pow10(out_exp)
    if abs(exp10) > MAX_EXACT_EXPONENT:
        return NAN
    big_n = int(numerator)
    big_d = int(denominator)
    int_shift = int(shift)
    if int_shift > 0:
        big_n *= 10**int_shift
    elif int_shift < 0:
        big_d *= 10**-int_shift
    return _number(f"{(2 * big_n + big_d) // (2 * big_d)}e-{out_exp}")


def _big_ratio_to_number(n: int, d: int) -> float:
    """``bigRatioToNumber``: the closest double (ties to even) to ``n / d``."""
    if n == 0:
        return 0.0
    s = 55 - (n.bit_length() - d.bit_length())
    sn = n << s if s > 0 else n
    sd = d << -s if s < 0 else d
    q = sn // sd
    sticky = sn % sd != 0
    drop = max(q.bit_length() - 53, s - 1074)
    m = q >> drop
    rest = q - (m << drop)
    half = 1 << (drop - 1) if drop >= 1 else 0
    if rest > half or (rest == half and (sticky or m & 1 == 1)):
        m += 1
    try:
        scale = 2.0 ** (drop - s)
    except OverflowError:
        scale = math.inf
    return float(m) * scale


def _divide_rational(numerator: str, denominator: str, div_exp: int) -> float:
    """``divideRational``: one rounding, NaN for a zero denominator."""
    n = _parse_int(numerator)
    d = _parse_int(denominator) * _pow10(div_exp)
    if d == 0:
        return NAN
    if _is_safe_integer(n) and _is_safe_integer(d):
        return n / d
    return _big_ratio_to_number(int(numerator), int(denominator) * 10**div_exp)


def _improper_numerator(whole: str, numerator: str, denominator: str) -> str:
    improper = _parse_int(whole) * _parse_int(denominator) + _parse_int(numerator)
    if _is_safe_integer(improper):
        return str(int(improper))
    return str(int(whole) * int(denominator) + int(numerator))


# ---- numericQuantity

_LEADING_SLASH = re.compile(rf"^[{WS}]*/")
_PERCENTAGE_SUFFIX = re.compile(rf"[{WS}]*%\Z")


@cache
def _currency_regexes() -> tuple[re.Pattern[str], re.Pattern[str]]:
    sc = unicode_class("Sc")
    return (
        re.compile(rf"^([-+]?)[{WS}]*([{sc}]+)[{WS}]*"),
        re.compile(rf"[{WS}]*([{sc}]+)[{WS}]*\Z"),
    )


def _space_superscript_numerators(text: str) -> str:
    """``.replace(/(\\p{Nd})([⁰-⁹]+\\s*[⁄/])/gu, "$1 $2")``: a space between a digit
    and the superscript numerator of a fraction after it."""
    out: list[str] = []
    i = 0
    while i < len(text):
        char = text[i]
        if _is_nd(char) and i + 1 < len(text) and text[i + 1] in _SUPER:
            j = i + 1
            while j < len(text) and text[j] in _SUPER:
                j += 1
            k = j
            while k < len(text) and text[k] in JS_WHITESPACE:
                k += 1
            if k < len(text) and text[k] in "⁄/":
                out.append(f"{char} {text[i + 1 : k + 1]}")
                i = k + 1
                continue
        out.append(char)
        i += 1
    return "".join(out)


def numeric_quantity(
    quantity: str | float | int, options: Options = DEFAULT_OPTIONS
) -> float | int | Verbose:
    """``numericQuantity``: the number ``quantity`` writes (``"1 1/2"`` is 1.5,
    ``"½"`` is 0.5), or NaN. An ``int`` answer is a bigint (``big_int_on_overflow``)."""
    opts = options
    original = quantity if isinstance(quantity, str) else _js_string(quantity)
    found: dict[str, object] = {}

    def answer(value: float | int) -> float | int | Verbose:
        if not opts.verbose:
            return value
        return Verbose(value=value, input=original, **found)  # pyright: ignore[reportArgumentType]

    def apply_percentage(value: float) -> float:
        return (
            value / 100
            if found.get("percentage_suffix") and opts.percentage != "number"
            else value
        )

    if not isinstance(quantity, str):
        return answer(quantity)
    working = original
    stripped = True
    while stripped:
        stripped = False
        if opts.allow_currency:
            prefix_re, suffix_re = _currency_regexes()
            prefix = prefix_re.match(working)
            if prefix is not None and prefix.group(2):
                found["currency_prefix"] = str(
                    found.get("currency_prefix") or ""
                ) + prefix.group(2)
                working = (prefix.group(1) or "") + working[len(prefix.group(0)) :]
                stripped = True
            suffix = suffix_re.search(working)
            if suffix is not None:
                found["currency_suffix"] = suffix.group(1) + str(
                    found.get("currency_suffix") or ""
                )
                working = working[: len(working) - len(suffix.group(0))]
                stripped = True
        if not found.get("percentage_suffix") and opts.percentage:
            pct = _PERCENTAGE_SUFFIX.search(working)
            if pct is not None:
                found["percentage_suffix"] = True
                working = working[: len(working) - len(pct.group(0))]
                stripped = True
    as_string = "".join(
        f" {VULGAR_FRACTION_TO_ASCII[c]}" if c in VULGAR_FRACTION_TO_ASCII else c
        for c in working
    )
    as_string = _space_superscript_numerators(as_string)
    as_string = "".join(SUPER_SUB_DIGIT_TO_ASCII.get(c, c) for c in as_string)
    as_string = normalize_digits(js_trim(as_string.replace("⁄", "/", 1)))
    if len(as_string) == 0:
        return answer(NAN)
    normalized = as_string
    if opts.decimal_separator == ",":
        commas = as_string.count(",")
        if commas == 1:
            normalized = as_string.replace(".", "_").replace(",", ".", 1)
        elif commas > 1:
            first = as_string.index(",")
            second = as_string.index(",", first + 1)
            normalized = as_string[:second].replace(".", "_").replace(",", ".", 1)
        else:
            normalized = as_string.replace(".", "_")
    result = NUMERIC_REGEX_WITH_TRAILING_INVALID.match(normalized)
    if result is None:
        if not opts.roman_numerals:
            return answer(NAN)
        return answer(apply_percentage(parse_roman_numerals(as_string)))
    consumed = len(result.group(0)) - len(result.group(7) or "")
    raw_trailing = js_trim(as_string[consumed:])
    if raw_trailing:
        found["trailing_invalid"] = raw_trailing
        if not opts.allow_trailing_invalid:
            return answer(NAN)
    sign, raw1, raw2 = result.group(1), result.group(2), result.group(3)
    if sign in ("-", "+"):
        found["sign"] = sign
    group1 = raw1.replace(",", "").replace("_", "")
    group2 = None if raw2 is None else raw2.replace(",", "").replace("_", "")
    divides = bool(found.get("percentage_suffix")) and opts.percentage != "number"
    if opts.big_int_on_overflow:
        big = _to_rounded_big_int(group1, group2, divides)
        if big is not None:
            return answer(-big if sign == "-" else big)
    final = _parse_int(group1)
    div_exp = 2 if divides else 0
    if not group2:
        if div_exp:
            final = _number(f"{group1}e-{div_exp}")
        return answer(-final if sign == "-" else final)
    rnd = opts.round
    round_to: int | None = (
        math.floor(max(0, rnd))
        if not isinstance(rnd, bool) and math.isfinite(rnd) and rnd < 309
        else None
    )
    exact = NAN
    if group2[0] in ".eE":
        fraction, exponent = _split_decimal(group2)
        digits = f"{group1 or '0'}{fraction}"
        if round_to is not None:
            exact = _round_rational(
                digits, "1", exponent - len(fraction), round_to, div_exp
            )
        elif div_exp and abs(exponent) <= MAX_EXACT_EXPONENT:
            exact = _number(f"{digits}e{int(exponent) - len(fraction) - div_exp}")
        if math.isnan(exact):
            final = _parse_float(f"{group1 or '0'}{group2}")
    elif _LEADING_SLASH.match(group2):
        denominator_text = js_trim(group2.replace("/", "", 1))
        numerator = _parse_int(group1)
        denominator = _parse_int(denominator_text)
        found["numerator"] = numerator
        found["denominator"] = denominator
        final = _js_div(numerator, denominator)
        if round_to is not None and denominator != 0:
            exact = _round_rational(group1, denominator_text, 0, round_to, div_exp)
        elif round_to is None:
            exact = _divide_rational(group1, denominator_text, div_exp)
    else:
        numerator_text, denominator_text = (js_trim(v) for v in group2.split("/")[:2])
        numerator = _parse_int(numerator_text)
        denominator = _parse_int(denominator_text)
        found["whole"] = final
        found["numerator"] = numerator
        found["denominator"] = denominator
        improper = _improper_numerator(group1, numerator_text, denominator_text)
        if round_to is not None and denominator != 0:
            exact = _round_rational(improper, denominator_text, 0, round_to, div_exp)
        elif round_to is None:
            exact = _divide_rational(improper, denominator_text, div_exp)
        final += _js_div(numerator, denominator)
    final = apply_percentage(final) if math.isnan(exact) else exact
    return answer(-final if sign == "-" else final)


def _parse_float(text: str) -> float:
    """``parseFloat`` of an unsigned decimal literal."""
    return float(text)


def _js_string(value: float | int) -> str:
    from foodable_api.core.js_number import number_to_string

    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return number_to_string(value)


def is_numeric_quantity(
    quantity: str | float | int, options: Options = DEFAULT_OPTIONS
) -> bool:
    """``isNumericQuantity``."""
    value = numeric_quantity(quantity, replace(options, verbose=False))
    return isinstance(value, int) or not math.isnan(value)  # pyright: ignore[reportArgumentType]
