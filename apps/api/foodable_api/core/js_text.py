"""JavaScript's string rules, where the api must answer as the TS server does.

``String.prototype.trim`` strips a fixed set (ECMAScript WhiteSpace and
LineTerminator): it takes U+FEFF, which ``str.strip`` keeps, and keeps U+001C to
U+001F and U+0085, which ``str.strip`` takes. ``.length`` counts UTF-16 code units,
so a character outside the BMP counts twice.
"""

import json
import re
import secrets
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


def js_trim(text: str) -> str:
    """``text.trim()``."""
    return text.strip(JS_WHITESPACE)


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
