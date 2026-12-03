"""The WHATWG URL parser, for the ``http`` and ``https`` URLs the OAuth redirect
allowlist judges and the callback is sent to.

TS reads a redirect URI with ``new URL``, judges the parsed URL and sends the code to
that same URL, so the api must parse it the same way: one parse, checked and built
from. This follows the URL Standard's basic URL parser (no base, no state override)
for the two special schemes it needs, step for step:

- leading and trailing C0 controls and spaces are trimmed, tabs and newlines removed
  anywhere, and a lone surrogate is U+FFFD (JS's USVString conversion);
- any number of ``/`` or ``\\`` may follow ``http:``;
- the host is percent-decoded, lowercased, and read as IPv4 when it ends in a number
  (``127.1``, ``0x7f.0.0.1`` and ``2130706433`` are all ``127.0.0.1``) or as IPv6 in
  brackets, serialized compressed;
- ``\\`` separates path segments, and ``.``, ``..``, ``%2e`` and ``%2e%2e`` segments
  are resolved;
- path, query and fragment are percent-encoded with their own sets.

- a host that is not ASCII, or has an ``xn--`` label, goes through UTS 46 as the
  standard's "domain to ASCII" does (``_domain_to_ascii``), so ``café.example`` is
  ``xn--caf-dma.example`` as in ``new URL``.

Two deliberate narrowings, both refusing what TS would accept, never the reverse: a
scheme other than ``http`` or ``https`` is not parsed, and neither is an IPv6 address
that ends in a dotted quad (see ``_parse_ipv6``).
"""

import unicodedata
from dataclasses import dataclass

import idna
from idna import core as idna_core

from foodable_api.core.js_text import to_usv

SPECIAL_PORTS = {"http": 80, "https": 443}

_C0_OR_SPACE = "".join(chr(c) for c in range(0x21))
C0_OR_SPACE = _C0_OR_SPACE
_HEX = frozenset("0123456789abcdefABCDEF")
_DIGITS = frozenset("0123456789")

# The URL Standard's percent-encode sets, for the printable ASCII each one adds to
# the C0 control set (C0 controls and everything above U+007E are always encoded).
_FRAGMENT_SET = frozenset(' "<>`')
_SPECIAL_QUERY_SET = frozenset(" \"#<>'")
_PATH_SET = frozenset(' "#<>?^`{}')
_USERINFO_SET = _PATH_SET | frozenset("/:;=@[\\]|")

# Forbidden host code points, plus the C0 controls, "%" and DEL for a domain.
_FORBIDDEN_DOMAIN = frozenset("\x00\t\n\r #/:<>?@[\\]^|%\x7f") | frozenset(
    chr(c) for c in range(0x20)
)
_SINGLE_DOT = frozenset({".", "%2e"})
_DOUBLE_DOT = frozenset({"..", ".%2e", "%2e.", "%2e%2e"})


@dataclass(frozen=True, slots=True)
class Url:
    """A parsed special URL, every part already as the URL Standard serializes it."""

    scheme: str
    username: str
    password: str
    host: str
    port: int | None
    path: tuple[str, ...]
    query: str | None
    fragment: str | None

    @property
    def pathname(self) -> str:
        return "/" + "/".join(self.path)

    @property
    def search(self) -> str:
        """``URL.search``: empty for no query and for an empty one alike."""
        return f"?{self.query}" if self.query else ""

    @property
    def hash(self) -> str:
        return f"#{self.fragment}" if self.fragment else ""

    def serialize(self, query: str | None) -> str:
        """``URL.href`` with ``query`` in place of this URL's own."""
        credentials = ""
        if self.username or self.password:
            credentials = self.username
            if self.password:
                credentials += f":{self.password}"
            credentials += "@"
        port = "" if self.port is None else f":{self.port}"
        text = f"{self.scheme}://{credentials}{self.host}{port}{self.pathname}"
        if query is not None:
            text += f"?{query}"
        if self.fragment is not None:
            text += f"#{self.fragment}"
        return text

    @property
    def href(self) -> str:
        return self.serialize(self.query)


def _utf8_escapes(char: str) -> str:
    return "".join(f"%{byte:02X}" for byte in char.encode("utf-8"))


def percent_encode(text: str, encode_set: frozenset[str]) -> str:
    """UTF-8 percent-encode ``text`` (a USV string) with ``encode_set``."""
    return "".join(
        char if " " <= char <= "~" and char not in encode_set else _utf8_escapes(char)
        for char in text
    )


def _percent_decode(text: str) -> bytes:
    """The URL Standard's percent-decode: an invalid escape stays as it is."""
    raw = text.encode("utf-8")
    out = bytearray()
    index = 0
    while index < len(raw):
        byte = raw[index]
        pair = raw[index + 1 : index + 3]
        if byte == 0x25 and len(pair) == 2 and all(chr(b) in _HEX for b in pair):
            out.append(int(pair, 16))
            index += 3
        else:
            out.append(byte)
            index += 1
    return bytes(out)


def _ipv4_number(part: str) -> int | None:
    radix = 10
    if len(part) >= 2 and part[:2] in ("0x", "0X"):
        radix, part = 16, part[2:]
    elif len(part) >= 2 and part[0] == "0":
        radix, part = 8, part[1:]
    if part == "":
        return 0
    digits = "0123456789abcdef"[:radix]
    if any(char.lower() not in digits for char in part):
        return None
    # A number this long is over 2^32 in any radix, so the host fails as an overflow;
    # skipping the conversion keeps Python's int-string digit limit out of reach.
    significant = part.lstrip("0")
    if len(significant) > 12:
        return 1 << 64
    return int(significant or "0", radix)


def _ends_in_a_number(host: str) -> bool:
    parts = host.split(".")
    if parts[-1] == "":
        if len(parts) == 1:
            return False
        parts.pop()
    last = parts[-1]
    if last and all(char in _DIGITS for char in last):
        return True
    return last != "" and _ipv4_number(last) is not None


def _parse_ipv4(host: str) -> str | None:
    parts = host.split(".")
    if parts[-1] == "" and len(parts) > 1:
        parts.pop()
    if len(parts) > 4:
        return None
    numbers: list[int] = []
    for part in parts:
        if part == "":
            return None
        number = _ipv4_number(part)
        if number is None:
            return None
        numbers.append(number)
    if any(n > 255 for n in numbers[:-1]):
        return None
    if numbers[-1] >= 256 ** (5 - len(numbers)):
        return None
    address = numbers[-1]
    for index, number in enumerate(numbers[:-1]):
        address += number * 256 ** (3 - index)
    return ".".join(str((address >> shift) & 0xFF) for shift in (24, 16, 8, 0))


def _parse_ipv6(text: str) -> list[int] | None:
    # Bun's parser (WebKit) refuses some addresses that end in a dotted quad and the
    # URL Standard allows ("[0:0:0:0::0.0.0.1]", but not "[0:0:0:0:0::0.0.0.1]"), with
    # no rule worth copying. Refuse every dotted quad instead: a narrowing (no real
    # callback spells loopback this way), so the api never takes one TS refuses.
    if "." in text:
        return None
    address = [0] * 8
    piece = 0
    compress: int | None = None
    pointer = 0

    def at(index: int) -> str:
        return text[index] if index < len(text) else ""

    if at(0) == ":":
        if at(1) != ":":
            return None
        pointer, piece = 2, 1
        compress = piece
    while at(pointer):
        if piece == 8:
            return None
        if at(pointer) == ":":
            if compress is not None:
                return None
            pointer += 1
            piece += 1
            compress = piece
            continue
        value = length = 0
        while length < 4 and at(pointer) and at(pointer) in _HEX:
            value = value * 16 + int(at(pointer), 16)
            pointer += 1
            length += 1
        if at(pointer) == ".":
            if length == 0:
                return None
            pointer -= length
            if piece > 6:
                return None
            seen = 0
            while at(pointer):
                v4: int | None = None
                if seen > 0:
                    if at(pointer) == "." and seen < 4:
                        pointer += 1
                    else:
                        return None
                if not at(pointer) or at(pointer) not in _DIGITS:
                    return None
                while at(pointer) and at(pointer) in _DIGITS:
                    number = int(at(pointer))
                    if v4 is None:
                        v4 = number
                    elif v4 == 0:
                        return None
                    else:
                        v4 = v4 * 10 + number
                    if v4 > 255:
                        return None
                    pointer += 1
                address[piece] = address[piece] * 0x100 + (v4 or 0)
                seen += 1
                if seen in (2, 4):
                    piece += 1
            if seen != 4:
                return None
            break
        if at(pointer) == ":":
            pointer += 1
            if not at(pointer):
                return None
        elif at(pointer):
            return None
        address[piece] = value
        piece += 1
    if compress is not None:
        swaps = piece - compress
        piece = 7
        while piece != 0 and swaps > 0:
            other = compress + swaps - 1
            address[piece], address[other] = address[other], address[piece]
            piece -= 1
            swaps -= 1
    elif piece != 8:
        return None
    return address


def _serialize_ipv6(address: list[int]) -> str:
    # The first longest run of two or more zero pieces is written "::".
    best_start, best_len = -1, 1
    index = 0
    while index < 8:
        if address[index] == 0:
            end = index
            while end < 8 and address[end] == 0:
                end += 1
            if end - index > best_len:
                best_start, best_len = index, end - index
            index = end
        else:
            index += 1
    out = ""
    ignore0 = False
    for index, piece in enumerate(address):
        if ignore0 and piece == 0:
            continue
        ignore0 = False
        if index == best_start:
            out += "::" if index == 0 else ":"
            ignore0 = True
            continue
        out += format(piece, "x")
        if index != 7:
            out += ":"
    return f"[{out}]"


_BIDI_RTL = frozenset({"R", "AL", "AN"})


def _decode_a_label(label: str, *, ascii_input: bool) -> str | None:
    """An ``xn--`` label's Unicode, or None where UTS 46 records an error: not ASCII,
    not Punycode, empty or all ASCII once decoded, or not a label UTS 46 maps to
    itself (NFC, every code point valid or a deviation, no dot).

    A decoded label that itself starts with ``xn--`` is refused only when the host
    was typed with non-ASCII (Bun's parser judges an all-ASCII host without that
    rule)."""
    if not label.isascii():
        return None
    # RFC 3492 consumes the last delimiter only after a basic code point, so an
    # encoded part that starts with its only "-" is no Punycode (Python's decoder
    # would take it).
    if label.rfind("-") == 4:
        return None
    try:
        decoded = label[4:].encode("ascii").decode("punycode")
    except UnicodeError:
        return None
    if decoded == "" or decoded.isascii() or "." in decoded:
        return None
    if _has_unassigned(decoded):
        return None
    if not ascii_input and decoded.startswith("xn--"):
        return None
    try:
        unchanged = idna_core.uts46_remap(decoded, std3_rules=False) == decoded
    except idna.IDNAError:
        return None
    return decoded if unchanged else None


def _label_is_valid(label: str, bidi_domain: bool) -> bool:
    """UTS 46's validity criteria a mapped label still has to meet: no leading
    combining mark, the joiner rules (CheckJoiners) and, in a domain with any
    right-to-left label, the Bidi Rule (CheckBidi)."""
    if not label:
        return True
    try:
        idna_core.check_initial_combiner(label)
        for pos, char in enumerate(label):
            if char in "\u200c\u200d" and not idna_core.valid_contextj(label, pos):
                return False
        if bidi_domain:
            idna_core.check_bidi(label, check_ltr=True)
    except idna.IDNAError, ValueError:
        # ValueError: idna has no data for a code point (one with no name).
        return False
    return True


def _has_unassigned(text: str) -> bool:
    """idna's UTS 46 table is newer than Bun's: a code point Python's Unicode has
    not assigned yet is refused, before and after mapping, as Bun refuses it (a
    narrowing where Bun's Unicode is newer than Python's)."""
    return any(unicodedata.category(char) == "Cn" for char in text)


def _domain_to_ascii(domain: str) -> str | None:
    """The URL Standard's "domain to ASCII" with beStrict false: UTS 46 ToASCII,
    Nontransitional, with CheckHyphens and VerifyDnsLength off, CheckBidi and
    CheckJoiners on, UseSTD3ASCIIRules off. None where it fails.

    An ASCII domain with no ``xn--`` label is only lowercased, as the standard's
    shortcut says."""
    labels = domain.split(".")
    if domain.isascii() and not any(
        label.lower().startswith("xn--") for label in labels
    ):
        return domain.lower()
    if _has_unassigned(domain):
        return None
    try:
        mapped = idna_core.uts46_remap(domain, std3_rules=False)
    except idna.IDNAError:
        return None
    if _has_unassigned(mapped):
        return None
    unicode_labels: list[str] = []
    for label in mapped.split("."):
        if label.startswith("xn--"):
            decoded = _decode_a_label(label, ascii_input=domain.isascii())
            if decoded is None:
                return None
            label = decoded
        unicode_labels.append(label)
    bidi_domain = any(
        unicodedata.bidirectional(char) in _BIDI_RTL
        for label in unicode_labels
        for char in label
    )
    if not all(_label_is_valid(label, bidi_domain) for label in unicode_labels):
        return None
    return ".".join(
        label if label.isascii() else "xn--" + label.encode("punycode").decode("ascii")
        for label in unicode_labels
    )


def _parse_host(text: str) -> str | None:
    if text.startswith("["):
        if not text.endswith("]"):
            return None
        address = _parse_ipv6(text[1:-1])
        return None if address is None else _serialize_ipv6(address)
    domain = _domain_to_ascii(_percent_decode(text).decode("utf-8", errors="replace"))
    if not domain or any(char in _FORBIDDEN_DOMAIN for char in domain):
        return None
    if _ends_in_a_number(domain):
        return _parse_ipv4(domain)
    return domain


def _parse_path(text: str, start: tuple[str, ...] = ()) -> tuple[str, ...]:
    """A special URL's path: ``/`` and ``\\`` separate, dot segments resolve.
    ``start`` is the base's path a relative reference goes on from."""
    segments = text.replace("\\", "/").split("/")
    if segments[0] == "":
        segments = segments[1:]  # the leading separator starts the path
    path: list[str] = list(start)
    for index, raw in enumerate(segments):
        last = index == len(segments) - 1
        lowered = raw.lower()
        if lowered in _DOUBLE_DOT:
            if path:
                path.pop()
            if last:
                path.append("")
        elif lowered in _SINGLE_DOT:
            if last:
                path.append("")
        else:
            path.append(percent_encode(raw, _PATH_SET))
    return tuple(path) or ("",)


def _scheme(text: str) -> tuple[str, str] | None:
    head, colon, rest = text.partition(":")
    if not colon or not head or not ("a" <= head[0].lower() <= "z"):
        return None
    if any(not (char.isascii() and (char.isalnum() or char in "+-.")) for char in head):
        return None
    return head.lower(), rest


def parse(raw: str) -> Url | None:
    """``new URL(raw)`` for an ``http`` or ``https`` URL; None where it throws (and
    for the two narrowings in the module docstring)."""
    text = to_usv(raw).strip(_C0_OR_SPACE)
    text = text.replace("\t", "").replace("\n", "").replace("\r", "")
    found = _scheme(text)
    if found is None or found[0] not in SPECIAL_PORTS:
        return None
    scheme, rest = found
    rest = rest.lstrip("/\\")
    fragment: str | None = None
    if "#" in rest:
        rest, fragment = rest.split("#", 1)
        fragment = percent_encode(fragment, _FRAGMENT_SET)
    query: str | None = None
    end = next((i for i, c in enumerate(rest) if c in "/\\?"), len(rest))
    authority, rest = rest[:end], rest[end:]
    if not rest.startswith("?"):
        cut = rest.find("?")
        path_text, rest = (rest, "") if cut < 0 else (rest[:cut], rest[cut:])
    else:
        path_text = ""
    if rest.startswith("?"):
        query = percent_encode(rest[1:], _SPECIAL_QUERY_SET)
    username = password = ""
    if "@" in authority:
        userinfo, authority = authority.rsplit("@", 1)
        name, _, secret = userinfo.partition(":")
        username = percent_encode(name, _USERINFO_SET)
        password = percent_encode(secret, _USERINFO_SET)
    host_text, port_text = _split_port(authority)
    if host_text == "" or port_text is None:
        return None
    host = _parse_host(host_text)
    if host is None:
        return None
    port: int | None = None
    if port_text:
        if any(char not in _DIGITS for char in port_text):
            return None
        # Leading zeros are allowed ("0009" is 9, as in new URL); more than five
        # significant digits is over 65535, so it never reaches int().
        significant = port_text.lstrip("0")
        if len(significant) > 5:
            return None
        port = int(significant or "0")
        if port > 65535:
            return None
        if port == SPECIAL_PORTS[scheme]:
            port = None
    return Url(
        scheme=scheme,
        username=username,
        password=password,
        host=host,
        port=port,
        path=_parse_path(path_text),
        query=query,
        fragment=fragment,
    )


def join(base: Url, raw: str) -> Url | None:
    """``new URL(raw, base)`` for an ``http`` or ``https`` base (a redirect's
    ``Location``); None where it throws or names another scheme. The URL
    Standard's basic URL parser with a base, for a special base:

    - a scheme other than the base's is an absolute URL (``http:foo`` is
      ``http://foo/``); the base's own scheme, or none, reads the rest against
      the base (``https:foo`` and ``https:/foo`` stay on its host);
    - two leading separators (``/`` or ``\\``, in any mix) start an authority,
      one starts a path on the base's host, ``?`` keeps the base's path, ``#``
      its path and query, and anything else replaces the base's last segment;
    - ``\\`` is a separator in the path only: the query and fragment keep it.
    """
    text = to_usv(raw).strip(_C0_OR_SPACE)
    text = text.replace("\t", "").replace("\n", "").replace("\r", "")
    found = _scheme(text)
    if found is not None:
        scheme, rest = found
        if scheme != base.scheme:
            return parse(text)
        text = rest
    if text[:2] in _AUTHORITY_STARTS:
        return parse(f"{base.scheme}:{text}")
    fragment: str | None = None
    if "#" in text:
        text, fragment = text.split("#", 1)
        fragment = percent_encode(fragment, _FRAGMENT_SET)
    # The base's query stays only when the reference is no more than a fragment.
    query = base.query if text == "" else None
    path = base.path
    if "?" in text:
        text, query = text.split("?", 1)
        query = percent_encode(query, _SPECIAL_QUERY_SET)
    if text.startswith(("/", "\\")):
        path = _parse_path(text)
    elif text:
        path = _parse_path(text, base.path[:-1])
    return Url(
        scheme=base.scheme,
        username=base.username,
        password=base.password,
        host=base.host,
        port=base.port,
        path=path,
        query=query,
        fragment=fragment,
    )


_AUTHORITY_STARTS = frozenset({"//", "\\\\", "/\\", "\\/"})


def _split_port(authority: str) -> tuple[str, str | None]:
    """The host and port text: the port starts at the first ``:`` outside brackets.
    The port is None when that ``:`` comes first (no host)."""
    inside = False
    for index, char in enumerate(authority):
        if char == "[":
            inside = True
        elif char == "]":
            inside = False
        elif char == ":" and not inside:
            if index == 0:
                return "", None
            return authority[:index], authority[index + 1 :]
    return authority, ""
