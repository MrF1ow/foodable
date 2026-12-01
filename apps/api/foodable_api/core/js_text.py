"""JavaScript's string rules, where the api must answer as the TS server does.

``String.prototype.trim`` strips a fixed set (ECMAScript WhiteSpace and
LineTerminator): it takes U+FEFF, which ``str.strip`` keeps, and keeps U+001C to
U+001F and U+0085, which ``str.strip`` takes. ``.length`` counts UTF-16 code units,
so a character outside the BMP counts twice.
"""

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
