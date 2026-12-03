"""JavaScript's number rules, where the api must read or print a number as the TS
server does.

* ``to_number`` is ``Number(value)`` for a JSON value: zod's ``z.coerce.number()``
  runs it on every argument it coerces, so ``"1e3"``, ``"0x10"``, ``" 7 "``, ``[250]``
  and ``true`` are numbers there, and ``"1_000"``, ``"+0x10"`` and ``{}`` are NaN.
* ``number_to_string`` is ``String(n)`` (``Number::toString``): ``1e+21``, ``1e-7``,
  ``0.1``, ``-0`` as ``0``, ``Infinity``, ``NaN``.
* ``math_round`` is ``Math.round``: halves go towards +infinity, a non-finite value
  stays as it is.
* ``to_integer_or_infinity`` is the spec's ``ToIntegerOrInfinity`` (``Date.UTC`` reads
  its fields through it).
* ``js_sum`` is ``xs.reduce((a, b) => a + b, 0)``: a plain left fold. Python's
  ``sum()`` over floats is compensated, so it can differ in the last digit
  (``0.1 + 0.2 + 0.3`` is ``0.6000000000000001`` in JS and ``0.6`` from ``sum``).
* ``js_json`` is JSON data with its numbers as ``JSON.stringify`` writes them, for a
  jsonb column or a cached payload: Postgres keeps a numeric's scale, so ``1.0`` and
  ``1`` are stored, and read back, differently.

A JSON number Python reads as an ``int`` is a double in JavaScript, so it is read as
the nearest double (and as an infinity past the largest).
"""

import math
import re
from collections.abc import Iterable
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, cast

from foodable_api.core.js_text import js_trim

NAN = float("nan")
INFINITY = float("inf")
MAX_SAFE_INTEGER = 2**53 - 1

# StrDecimalLiteral: ASCII digits, one optional point, an optional exponent; or
# Infinity. A sign may lead either.
_DECIMAL = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)
_INFINITY = re.compile(r"[+-]?Infinity")
# NonDecimalIntegerLiteral: no sign, no separators.
_RADIX = {"0x": 16, "0X": 16, "0o": 8, "0O": 8, "0b": 2, "0B": 2}
_RADIX_DIGITS = {
    16: re.compile(r"[0-9a-fA-F]+", re.ASCII),
    8: re.compile(r"[0-7]+", re.ASCII),
    2: re.compile(r"[01]+", re.ASCII),
}


def _int_to_double(value: int) -> float:
    try:
        return float(value)
    except OverflowError:
        return INFINITY if value > 0 else -INFINITY


def string_to_number(text: str) -> float:
    """``Number(text)`` for a string (``StringToNumber``)."""
    stripped = js_trim(text)
    if stripped == "":
        return 0.0
    if _INFINITY.fullmatch(stripped):
        return -INFINITY if stripped.startswith("-") else INFINITY
    if _DECIMAL.fullmatch(stripped):
        return float(stripped)
    radix = _RADIX.get(stripped[:2])
    if radix is not None and _RADIX_DIGITS[radix].fullmatch(stripped[2:]):
        return _int_to_double(int(stripped[2:], radix))
    return NAN


def to_js_string(value: Any) -> str:
    """``String(value)`` for a JSON value (an array joins its items with ``,``)."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int | float):
        return number_to_string(_as_double(value))
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return ",".join(
            "" if item is None else to_js_string(item)
            for item in cast(list[Any], value)
        )
    return "[object Object]"


def _as_double(value: int | float) -> float:
    return _int_to_double(value) if isinstance(value, int) else value


def to_number(value: Any) -> float:
    """``Number(value)`` for a JSON value (``ToNumber``)."""
    if value is None:
        return 0.0
    if value is True:
        return 1.0
    if value is False:
        return 0.0
    if isinstance(value, int | float):
        return _as_double(value)
    if isinstance(value, str):
        return string_to_number(value)
    if isinstance(value, list):
        # ToPrimitive of an array is its join.
        return string_to_number(to_js_string(value))
    return NAN


def number_to_string(value: float) -> str:
    """``String(n)``: ``Number::toString(10)``."""
    if math.isnan(value):
        return "NaN"
    if value == 0:
        return "0"
    if value < 0:
        return "-" + number_to_string(-value)
    if math.isinf(value):
        return "Infinity"
    # repr is the shortest decimal that reads back as the same double, which is the
    # digit string the spec asks for (k as small as possible, nearest on a tie).
    sign, digit_tuple, exponent = Decimal(repr(value)).normalize().as_tuple()
    del sign
    digits = "".join(str(d) for d in digit_tuple)
    k = len(digits)
    n = int(exponent) + k
    if k <= n <= 21:
        return digits + "0" * (n - k)
    if 0 < n <= 21:
        return f"{digits[:n]}.{digits[n:]}"
    if -6 < n <= 0:
        return "0." + "0" * -n + digits
    e = n - 1
    mantissa = digits if k == 1 else f"{digits[0]}.{digits[1:]}"
    return f"{mantissa}e{'+' if e >= 0 else '-'}{abs(e)}"


def math_round(value: float) -> float:
    """``Math.round``: the nearest integer, a half towards +infinity."""
    if not math.isfinite(value) or value == math.floor(value):
        return value
    below = math.floor(value)
    return float(below + 1 if value - below >= 0.5 else below)


def to_integer_or_infinity(value: float) -> float:
    """``ToIntegerOrInfinity``: NaN is 0, the rest is truncated toward zero."""
    if math.isnan(value):
        return 0.0
    if math.isinf(value):
        return value
    return float(math.trunc(value))


def js_sum(values: Iterable[float]) -> float:
    """``values.reduce((a, b) => a + b, 0)``: added left to right, uncompensated."""
    total = 0.0
    for v in values:
        total += v
    return total


def is_integer(value: float) -> bool:
    """``Number.isInteger``."""
    return math.isfinite(value) and value == math.floor(value)


def to_fixed(value: float, digits: int) -> str:
    """``Number.prototype.toFixed``: the double's exact value, rounded half up.
    From 1e21 up (and for NaN and the infinities) it is ``String(x)``, as in JS."""
    if not math.isfinite(value) or abs(value) >= 1e21:
        return number_to_string(float(value))
    # -0 is not below zero, so it has no sign; -0.04 keeps one ("-0.0").
    exact = Decimal(0.0 if value == 0 else float(value))
    return str(exact.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def js_json(value: Any) -> Any:
    """``value`` (JSON data) with each whole float as an int, so ``json.dumps`` writes
    ``1`` where it would write ``1.0``, as ``JSON.stringify`` does. From 1e21 up both
    write an exponent, so those stay floats."""
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e21:
        return int(value)
    if isinstance(value, dict):
        return {k: js_json(v) for k, v in cast(dict[Any, Any], value).items()}
    if isinstance(value, list | tuple):
        return [js_json(v) for v in cast(list[Any], value)]
    return value
