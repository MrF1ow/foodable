"""Where a sign-in may send the browser afterwards (``isSafeShareReturnPath``).

A port of ``apps/server/src/domain/share.ts``: only a same-origin ``/share`` or
``/share/probe`` path, with its query percent-encoded as ``URL.search`` spells it,
up to 64 KiB, with no control characters, no backslash, no ``//`` and no dot
segment (raw or percent-encoded). Anything else returns to ``/``, so a login link
can never become an open redirect.
"""

import re
from urllib.parse import quote, unquote, urlsplit

from foodable_api.core.js_text import js_trim

SHARE_RETURN_PATH_MAX = 64 * 1024
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_ALLOWED = frozenset({"/share", "/share/probe"})
# WHATWG URL's special-query percent-encode set leaves these printable ASCII
# characters as they are; it encodes space, '"', "#", "<", ">", "'" and anything
# outside ASCII as UTF-8, and keeps an existing "%XX" untouched.
_QUERY_SAFE = "!$%&()*+,-./:;=?@[\\]^_`{|}~"
_SURROGATE = re.compile(r"[\ud800-\udfff]")


_HEX = frozenset("0123456789abcdefABCDEF")


def _has_malformed_escape(text: str) -> bool:
    """A "%" not followed by two hex digits: JS's ``decodeURIComponent`` throws on it,
    where ``unquote`` keeps it as it is."""
    return any(
        char == "%"
        and not (len(pair := text[i + 1 : i + 3]) == 2 and set(pair) <= _HEX)
        for i, char in enumerate(text)
    )


def _has_dot_segment(path: str) -> bool:
    for segment in path.split("/"):
        if not segment:
            continue
        try:
            decoded = unquote(segment, errors="strict")
        except UnicodeDecodeError:
            return True
        if segment in (".", "..") or decoded in (".", ".."):
            return True
    return False


def safe_share_path(path: str) -> str | None:
    """``pathname + search`` when ``path`` is a safe share return path, else None."""
    if not path or len(path) > SHARE_RETURN_PATH_MAX:
        return None
    if not path.startswith("/") or path.startswith("//") or "\\" in path:
        return None
    if _CONTROL.search(path):
        return None
    raw_path = path.split("?", 1)[0]
    if _has_malformed_escape(raw_path):
        return None
    try:
        decoded = unquote(raw_path, errors="strict")
    except UnicodeDecodeError:
        return None
    if _CONTROL.search(decoded) or _has_dot_segment(raw_path):
        return None
    parts = urlsplit(path)
    if parts.scheme or parts.netloc or parts.path not in _ALLOWED:
        return None
    # A "#" ends the path for a browser; the fragment never reaches the server.
    query = f"?{_encode_query(parts.query)}" if parts.query else ""
    return f"{parts.path}{query}"


def _encode_query(query: str) -> str:
    """The query as ``URL.search`` spells it, so it fits in a ``Location`` header."""
    return quote(_SURROGATE.sub("\ufffd", query), safe=_QUERY_SAFE)


def safe_return_path(path: str | None) -> str:
    """The share path to return to after signing in, else ``/``."""
    return (safe_share_path(js_trim(path)) if path else None) or "/"
