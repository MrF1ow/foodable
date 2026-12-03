"""JavaScript's string rules, where the api must answer as the TS server does.

``String.prototype.trim`` strips a fixed set (ECMAScript WhiteSpace and
LineTerminator): it takes U+FEFF, which ``str.strip`` keeps, and keeps U+001C to
U+001F and U+0085, which ``str.strip`` takes. ``.length`` counts UTF-16 code units,
so a character outside the BMP counts twice.
"""

import json
import re
import secrets
import unicodedata
from functools import cache
from typing import Annotated, Any, cast

from pydantic import AfterValidator
from pydantic_core import PydanticCustomError

# Code points, so no invisible character sits in the source.
JS_WHITESPACE = "".join(
    chr(c)
    for c in (
        *range(0x09, 0x0E),  # tab, line feed, vertical tab, form feed, return
        0x20,
        0xA0,
        0x1680,
        *range(0x2000, 0x200B),
        0x2028,
        0x2029,
        0x202F,
        0x205F,
        0x3000,
        0xFEFF,
    )
)

# JS's ``\s+``: a run of that same set (Python's ``\s`` misses U+FEFF and takes
# U+001C to U+001F and U+0085).
JS_SPACE_RUN = re.compile(f"[{re.escape(JS_WHITESPACE)}]+")

# JS's ``\s`` for a Python pattern, the one spelling every port uses (with
# ``re.ASCII`` for ``\d``, ``\w``, ``\b`` and ``re.I``): ``JS_WS`` is ``\s``,
# ``JS_NOT_WS`` is ``\S``, and ``JS_WS_BODY`` goes inside a larger class
# (``[^{JS_WS_BODY};]`` is JS's ``[^\s;]``).
JS_WS_BODY = re.escape(JS_WHITESPACE)
JS_WS = f"[{JS_WS_BODY}]"
JS_NOT_WS = f"[^{JS_WS_BODY}]"


@cache
def unicode_class(*categories: str) -> str:
    """A character class body of every code point whose general category starts
    with one of ``categories`` (``\\p{Nd}`` is ``unicode_class("Nd")``, ``\\p{L}``
    is ``unicode_class("L")``), as ranges."""
    ranges: list[str] = []
    start: int | None = None
    for code in range(0x110001):
        inside = code <= 0x10FFFF and unicodedata.category(chr(code)).startswith(
            categories
        )
        if inside and start is None:
            start = code
        elif not inside and start is not None:
            end = code - 1
            first = re.escape(chr(start))
            ranges.append(first if end == start else f"{first}-{re.escape(chr(end))}")
            start = None
    return "".join(ranges)


def ranges_class(ranges: tuple[tuple[int, int], ...]) -> str:
    """A character class body for inclusive code point ``ranges``."""
    return "".join(
        re.escape(chr(a)) if a == b else f"{re.escape(chr(a))}-{re.escape(chr(b))}"
        for a, b in ranges
    )


# JS's emoji properties, which ``unicodedata`` does not have.

# \p{Extended_Pictographic} as Bun 1.4.4 (JavaScriptCore) has it: inclusive code point ranges.
EXTENDED_PICTOGRAPHIC: tuple[tuple[int, int], ...] = (
    (0xA9, 0xA9),
    (0xAE, 0xAE),
    (0x203C, 0x203C),
    (0x2049, 0x2049),
    (0x2122, 0x2122),
    (0x2139, 0x2139),
    (0x2194, 0x2199),
    (0x21A9, 0x21AA),
    (0x231A, 0x231B),
    (0x2328, 0x2328),
    (0x23CF, 0x23CF),
    (0x23E9, 0x23F3),
    (0x23F8, 0x23FA),
    (0x24C2, 0x24C2),
    (0x25AA, 0x25AB),
    (0x25B6, 0x25B6),
    (0x25C0, 0x25C0),
    (0x25FB, 0x25FE),
    (0x2600, 0x2604),
    (0x260E, 0x260E),
    (0x2611, 0x2611),
    (0x2614, 0x2615),
    (0x2618, 0x2618),
    (0x261D, 0x261D),
    (0x2620, 0x2620),
    (0x2622, 0x2623),
    (0x2626, 0x2626),
    (0x262A, 0x262A),
    (0x262E, 0x262F),
    (0x2638, 0x263A),
    (0x2640, 0x2640),
    (0x2642, 0x2642),
    (0x2648, 0x2653),
    (0x265F, 0x2660),
    (0x2663, 0x2663),
    (0x2665, 0x2666),
    (0x2668, 0x2668),
    (0x267B, 0x267B),
    (0x267E, 0x267F),
    (0x2692, 0x2697),
    (0x2699, 0x2699),
    (0x269B, 0x269C),
    (0x26A0, 0x26A1),
    (0x26A7, 0x26A7),
    (0x26AA, 0x26AB),
    (0x26B0, 0x26B1),
    (0x26BD, 0x26BE),
    (0x26C4, 0x26C5),
    (0x26C8, 0x26C8),
    (0x26CE, 0x26CF),
    (0x26D1, 0x26D1),
    (0x26D3, 0x26D4),
    (0x26E9, 0x26EA),
    (0x26F0, 0x26F5),
    (0x26F7, 0x26FA),
    (0x26FD, 0x26FD),
    (0x2702, 0x2702),
    (0x2705, 0x2705),
    (0x2708, 0x270D),
    (0x270F, 0x270F),
    (0x2712, 0x2712),
    (0x2714, 0x2714),
    (0x2716, 0x2716),
    (0x271D, 0x271D),
    (0x2721, 0x2721),
    (0x2728, 0x2728),
    (0x2733, 0x2734),
    (0x2744, 0x2744),
    (0x2747, 0x2747),
    (0x274C, 0x274C),
    (0x274E, 0x274E),
    (0x2753, 0x2755),
    (0x2757, 0x2757),
    (0x2763, 0x2764),
    (0x2795, 0x2797),
    (0x27A1, 0x27A1),
    (0x27B0, 0x27B0),
    (0x27BF, 0x27BF),
    (0x2934, 0x2935),
    (0x2B05, 0x2B07),
    (0x2B1B, 0x2B1C),
    (0x2B50, 0x2B50),
    (0x2B55, 0x2B55),
    (0x3030, 0x3030),
    (0x303D, 0x303D),
    (0x3297, 0x3297),
    (0x3299, 0x3299),
    (0x1F004, 0x1F004),
    (0x1F02C, 0x1F02F),
    (0x1F094, 0x1F09F),
    (0x1F0AF, 0x1F0B0),
    (0x1F0C0, 0x1F0C0),
    (0x1F0CF, 0x1F0D0),
    (0x1F0F6, 0x1F0FF),
    (0x1F170, 0x1F171),
    (0x1F17E, 0x1F17F),
    (0x1F18E, 0x1F18E),
    (0x1F191, 0x1F19A),
    (0x1F1AE, 0x1F1E5),
    (0x1F201, 0x1F20F),
    (0x1F21A, 0x1F21A),
    (0x1F22F, 0x1F22F),
    (0x1F232, 0x1F23A),
    (0x1F23C, 0x1F23F),
    (0x1F249, 0x1F25F),
    (0x1F266, 0x1F321),
    (0x1F324, 0x1F393),
    (0x1F396, 0x1F397),
    (0x1F399, 0x1F39B),
    (0x1F39E, 0x1F3F0),
    (0x1F3F3, 0x1F3F5),
    (0x1F3F7, 0x1F3FA),
    (0x1F400, 0x1F4FD),
    (0x1F4FF, 0x1F53D),
    (0x1F549, 0x1F54E),
    (0x1F550, 0x1F567),
    (0x1F56F, 0x1F570),
    (0x1F573, 0x1F57A),
    (0x1F587, 0x1F587),
    (0x1F58A, 0x1F58D),
    (0x1F590, 0x1F590),
    (0x1F595, 0x1F596),
    (0x1F5A4, 0x1F5A5),
    (0x1F5A8, 0x1F5A8),
    (0x1F5B1, 0x1F5B2),
    (0x1F5BC, 0x1F5BC),
    (0x1F5C2, 0x1F5C4),
    (0x1F5D1, 0x1F5D3),
    (0x1F5DC, 0x1F5DE),
    (0x1F5E1, 0x1F5E1),
    (0x1F5E3, 0x1F5E3),
    (0x1F5E8, 0x1F5E8),
    (0x1F5EF, 0x1F5EF),
    (0x1F5F3, 0x1F5F3),
    (0x1F5FA, 0x1F64F),
    (0x1F680, 0x1F6C5),
    (0x1F6CB, 0x1F6D2),
    (0x1F6D5, 0x1F6E5),
    (0x1F6E9, 0x1F6E9),
    (0x1F6EB, 0x1F6F0),
    (0x1F6F3, 0x1F6FF),
    (0x1F7DA, 0x1F7FF),
    (0x1F80C, 0x1F80F),
    (0x1F848, 0x1F84F),
    (0x1F85A, 0x1F85F),
    (0x1F888, 0x1F88F),
    (0x1F8AE, 0x1F8AF),
    (0x1F8BC, 0x1F8BF),
    (0x1F8C2, 0x1F8CF),
    (0x1F8D9, 0x1F8FF),
    (0x1F90C, 0x1F93A),
    (0x1F93C, 0x1F945),
    (0x1F947, 0x1F9FF),
    (0x1FA58, 0x1FA5F),
    (0x1FA6E, 0x1FAFF),
    (0x1FC00, 0x1FFFD),
)

# \p{Emoji_Presentation} as Bun 1.4.4 (JavaScriptCore) has it: inclusive code point ranges.
EMOJI_PRESENTATION: tuple[tuple[int, int], ...] = (
    (0x231A, 0x231B),
    (0x23E9, 0x23EC),
    (0x23F0, 0x23F0),
    (0x23F3, 0x23F3),
    (0x25FD, 0x25FE),
    (0x2614, 0x2615),
    (0x2648, 0x2653),
    (0x267F, 0x267F),
    (0x2693, 0x2693),
    (0x26A1, 0x26A1),
    (0x26AA, 0x26AB),
    (0x26BD, 0x26BE),
    (0x26C4, 0x26C5),
    (0x26CE, 0x26CE),
    (0x26D4, 0x26D4),
    (0x26EA, 0x26EA),
    (0x26F2, 0x26F3),
    (0x26F5, 0x26F5),
    (0x26FA, 0x26FA),
    (0x26FD, 0x26FD),
    (0x2705, 0x2705),
    (0x270A, 0x270B),
    (0x2728, 0x2728),
    (0x274C, 0x274C),
    (0x274E, 0x274E),
    (0x2753, 0x2755),
    (0x2757, 0x2757),
    (0x2795, 0x2797),
    (0x27B0, 0x27B0),
    (0x27BF, 0x27BF),
    (0x2B1B, 0x2B1C),
    (0x2B50, 0x2B50),
    (0x2B55, 0x2B55),
    (0x1F004, 0x1F004),
    (0x1F0CF, 0x1F0CF),
    (0x1F18E, 0x1F18E),
    (0x1F191, 0x1F19A),
    (0x1F1E6, 0x1F1FF),
    (0x1F201, 0x1F201),
    (0x1F21A, 0x1F21A),
    (0x1F22F, 0x1F22F),
    (0x1F232, 0x1F236),
    (0x1F238, 0x1F23A),
    (0x1F250, 0x1F251),
    (0x1F300, 0x1F320),
    (0x1F32D, 0x1F335),
    (0x1F337, 0x1F37C),
    (0x1F37E, 0x1F393),
    (0x1F3A0, 0x1F3CA),
    (0x1F3CF, 0x1F3D3),
    (0x1F3E0, 0x1F3F0),
    (0x1F3F4, 0x1F3F4),
    (0x1F3F8, 0x1F43E),
    (0x1F440, 0x1F440),
    (0x1F442, 0x1F4FC),
    (0x1F4FF, 0x1F53D),
    (0x1F54B, 0x1F54E),
    (0x1F550, 0x1F567),
    (0x1F57A, 0x1F57A),
    (0x1F595, 0x1F596),
    (0x1F5A4, 0x1F5A4),
    (0x1F5FB, 0x1F64F),
    (0x1F680, 0x1F6C5),
    (0x1F6CC, 0x1F6CC),
    (0x1F6D0, 0x1F6D2),
    (0x1F6D5, 0x1F6D8),
    (0x1F6DC, 0x1F6DF),
    (0x1F6EB, 0x1F6EC),
    (0x1F6F4, 0x1F6FC),
    (0x1F7E0, 0x1F7EB),
    (0x1F7F0, 0x1F7F0),
    (0x1F90C, 0x1F93A),
    (0x1F93C, 0x1F945),
    (0x1F947, 0x1F9FF),
    (0x1FA70, 0x1FA7C),
    (0x1FA80, 0x1FA8A),
    (0x1FA8E, 0x1FAC6),
    (0x1FAC8, 0x1FAC8),
    (0x1FACD, 0x1FADC),
    (0x1FADF, 0x1FAEA),
    (0x1FAEF, 0x1FAF8),
)


def js_trim(text: str) -> str:
    """``text.trim()``."""
    return text.strip(JS_WHITESPACE)


def js_trim_start(text: str) -> str:
    """``text.trimStart()``."""
    return text.lstrip(JS_WHITESPACE)


def js_trim_end(text: str) -> str:
    """``text.trimEnd()``."""
    return text.rstrip(JS_WHITESPACE)


def js_slice(text: str, start: int, end: int) -> str:
    """``text.slice(start, end)`` (and ``substring``) for indices from 0, in UTF-16
    code units: a cut through a surrogate pair leaves its half."""
    units = text.encode("utf-16-le", "surrogatepass")
    return units[2 * start : 2 * max(start, end)].decode("utf-16-le", "surrogatepass")


def js_length(text: str) -> int:
    """``text.length``: UTF-16 code units."""
    return len(text) + sum(1 for char in text if ord(char) > 0xFFFF)


def to_usv(text: str) -> str:
    """JS's USVString conversion (``new URL``, ``TextEncoder``, hashing): each lone
    surrogate becomes U+FFFD."""
    return "".join("\ufffd" if "\ud800" <= char <= "\udfff" else char for char in text)


def has_lone_surrogate(text: str) -> bool:
    """A JS string may hold a lone surrogate (JSON's ``"\\ud800"``); UTF-8 cannot."""
    return any("\ud800" <= char <= "\udfff" for char in text)


def is_postgres_text(text: str) -> bool:
    """Whether Postgres text can hold ``text``: no NUL and no lone surrogate. A value
    that fails names no stored row, so a lookup can answer "none" without a query."""
    return "\x00" not in text and not has_lone_surrogate(text)


def postgres_text(text: str) -> str:
    """``text`` unchanged, or a pydantic ``postgres_text`` error when it holds a NUL
    (a validator for text a REST body takes; ``PostgresText`` uses it)."""
    if "\x00" in text:
        raise PydanticCustomError("postgres_text", "Text cannot hold a NUL character")
    return text


type PostgresText = Annotated[str, AfterValidator(postgres_text)]
"""A REST body's text that Postgres can store: a NUL is a 422, never a failed
statement (a 500). A lone surrogate is written as U+FFFD, as Bun.sql writes it
(``core/db``'s string dumper)."""


def json_stringify(value: Any) -> str:
    """``JSON.stringify(value)`` of JSON data: compact, other characters as they are,
    and a lone surrogate as its lower-case escape (where ``json.dumps`` with
    ``ensure_ascii=False`` writes the character itself)."""
    text = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m.group(0)):04x}", text)


def text_decoder_decode(body: bytes) -> str:
    """``new TextDecoder().decode(body)``, as the TS transport reads an /mcp body (the
    SDK's ``readRequestBody``): UTF-8 with each ill-formed subsequence as one U+FFFD
    (Python's ``replace`` and WHATWG both take the maximal subpart, so CESU surrogate
    bytes are three), and one leading BOM dropped."""
    text = body.decode("utf-8", "replace")
    return text.removeprefix("\ufeff")


_HEX = frozenset("0123456789abcdefABCDEF")
_MARK_OPEN = "\ufdd0"
_MARK_CLOSE = "\ufdd1"


def _hex4(text: str, at: int) -> int | None:
    digits = text[at : at + 4]
    if len(digits) != 4 or not all(c in _HEX for c in digits):
        return None
    return int(digits, 16)


class SurrogateMarks:
    """One /mcp request's lone surrogates, carried through the code that cannot hold
    them.

    ``JSON.parse`` keeps a lone surrogate (``"\\ud800"``) and the TS tools compare,
    trim and echo it as it came; only a Postgres write and a hash see U+FFFD. Here the
    2025 transport's JSON parser refuses the escape, and JSON serialization cannot write
    the character. So the body's lone-surrogate escapes become marks (``carry``), the
    tool's arguments get the surrogates back (``restore``), the tool's answer has its
    surrogates marked again (``hide``), and the response bytes write each mark as the
    escape ``JSON.stringify`` writes (``wire``).

    A mark is two noncharacters around a random per-request tag and the code, so no
    text a client sends can be read as one.
    """

    def __init__(self) -> None:
        # 48 random bits keep a mark at 22 UTF-8 bytes: a 1 MiB body of nothing but
        # 6-byte escapes then carries to under the transport's own 4 MiB limit.
        tag = secrets.token_hex(6)
        self.made = False
        self._open = _MARK_OPEN + tag
        self._text = re.compile(re.escape(self._open) + "([0-9a-f]{4})" + _MARK_CLOSE)
        # On the wire a mark is UTF-8 (pydantic's JSON) or ASCII escapes (json.dumps).
        # A Python ``repr`` in an error message writes a mark as ``\\ufdd0`` text,
        # which JSON then writes with its backslash doubled: keep that backslash count.
        self._bytes = re.compile(
            b"(?:\xef\xb7\x90|(\\\\{1,2})ufdd0)"
            + tag.encode()
            + b"([0-9a-f]{4})(?:\xef\xb7\x91|\\\\{1,2}ufdd1)"
        )
        self._tag = tag.encode()

    def _mark(self, code: int) -> str:
        return f"{self._open}{code:04x}{_MARK_CLOSE}"

    def carry(self, body: str) -> str:
        """A JSON text with each lone-surrogate escape (``\\ud800`` with no partner)
        written as a mark, and nothing else changed."""
        if "\\u" not in body:
            return body
        out: list[str] = []
        at = 0
        while (slash := body.find("\\", at)) != -1:
            out.append(body[at:slash])
            code = (
                _hex4(body, slash + 2) if body[slash + 1 : slash + 2] == "u" else None
            )
            if code is None:
                # Any other escape, ``\\\\`` included, is two characters kept as they are.
                out.append(body[slash : slash + 2])
                at = slash + 2
                continue
            if 0xD800 <= code <= 0xDBFF and body[slash + 6 : slash + 8] == "\\u":
                low = _hex4(body, slash + 8)
                if low is not None and 0xDC00 <= low <= 0xDFFF:
                    out.append(body[slash : slash + 12])
                    at = slash + 12
                    continue
            if 0xD800 <= code <= 0xDFFF:
                self.made = True
                out.append(self._mark(code))
            else:
                out.append(body[slash : slash + 6])
            at = slash + 6
        out.append(body[at:])
        return "".join(out)

    def restore(self, value: Any) -> Any:
        """``value`` (parsed JSON) with each mark back as its lone surrogate.

        It walks ``value`` only when ``carry`` made a mark, so a deeply nested argument
        with no lone surrogate reaches the tool's own refusal untouched."""
        if not self.made:
            return value
        if isinstance(value, str):
            if _MARK_OPEN not in value:
                return value
            return self._text.sub(lambda m: chr(int(m.group(1), 16)), value)
        if isinstance(value, list):
            return [self.restore(item) for item in cast("list[Any]", value)]
        if isinstance(value, dict):
            return {
                self.restore(k): self.restore(v)
                for k, v in cast("dict[Any, Any]", value).items()
            }
        return value

    def hide(self, value: Any) -> Any:
        """``value`` (JSON) with each lone surrogate written as a mark."""
        if isinstance(value, str):
            if not has_lone_surrogate(value):
                return value
            return _LONE_SURROGATE.sub(lambda m: self._mark(ord(m.group(0))), value)
        if isinstance(value, list):
            return [self.hide(item) for item in cast("list[Any]", value)]
        if isinstance(value, dict):
            return {
                self.hide(k): self.hide(v)
                for k, v in cast("dict[Any, Any]", value).items()
            }
        return value

    def wire(self, chunk: bytes) -> bytes:
        """Response bytes with each mark written as ``JSON.stringify`` writes a lone
        surrogate: its lower-case ``\\uXXXX`` escape."""
        if self._tag not in chunk:
            return chunk
        return self._bytes.sub(
            lambda m: (m.group(1) or b"\\") + b"u" + m.group(2), chunk
        )


_LONE_SURROGATE = re.compile("[\ud800-\udfff]")
