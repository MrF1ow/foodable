"""The safe fetcher: GET a public web page for a recipe import, and nothing else.

A port of ``apps/server/src/fetch-safe.ts`` (with the ``robots-parser`` rules it
uses). Every hop is checked before it is requested:

- the URL must be ``https`` on port 443 with no user or password, its host a dotted
  name that is not ``localhost``, ``*.local``, ``*.internal`` or ``*.home.arpa``, or a
  public IP literal;
- the host is resolved and every address must be public: private, loopback,
  link-local (the cloud metadata address included), shared, documentation,
  multicast and the IPv6 transition prefixes are refused (``blocked_address``);
- the connection goes to an address that was checked, never to a second DNS
  answer: the request is sent to the IP with the original ``Host`` header and TLS
  server name, so rebinding cannot reach an address that was not checked;
- a redirect is followed by hand (at most 3 for a page, 5 for robots.txt), and its
  target is checked the same way, robots.txt included;
- robots.txt is honoured for the ``Foodable`` agent and cached for a day; the body
  is capped (3 MB a page, 512 KB robots.txt) and the whole fetch has one deadline.

``SafeFetcher`` takes its network as two seams, ``send`` and ``resolve``, so tests
drive it without a network.
"""

import asyncio
import contextlib
import ipaddress
import math
import re
import socket
import ssl
import time
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

import httpx

from foodable_api.core import whatwg_url
from foodable_api.core.js_text import JS_WS_BODY, js_slice, js_trim
from foodable_api.version import version


def foodable_user_agent() -> str:
    return (
        f"Mozilla/5.0 (compatible; Foodable/{version()}; "
        "+https://github.com/MrF1ow/foodable/blob/main/docs/fetcher.md)"
    )


_ROBOTS_UA = "Foodable"
DEFAULT_TIMEOUT_S = 10.0
DEFAULT_MIN_ATTEMPT_S = 2.0
DEFAULT_MAX_BYTES = 3 * 1024 * 1024
ROBOTS_MAX_BYTES = 512 * 1024
MAX_PAGE_REDIRECTS = 3
MAX_ROBOTS_REDIRECTS = 5
DEFAULT_ROBOTS_TTL_S = 24 * 60 * 60.0

type FetchFailure = Literal[
    "invalid_link",
    "blocked_address",
    "host_not_allowed",
    "robots_disallowed",
    "site_refused",
    "not_found",
    "timeout",
    "too_large",
    "bad_content_type",
    "too_many_redirects",
    "http_error",
    "network_error",
]


@dataclass(frozen=True, slots=True)
class FetchOk:
    url: str
    status: int
    content_type: str
    body: str
    ok: Literal[True] = True


@dataclass(frozen=True, slots=True)
class FetchFailed:
    reason: FetchFailure
    status: int | None
    detail: str
    # The failing hop's URL and its memory host (``normalizeMemoryHost``), when known.
    url: str | None = None
    host: str | None = None
    ok: Literal[False] = False


type FetchOutcome = FetchOk | FetchFailed


# ---- addresses


def _parse_ipv4(ip: str) -> list[int] | None:
    parts = ip.split(".")
    if len(parts) != 4:
        return None
    octets: list[int] = []
    for part in parts:
        if part == "" or not re.fullmatch(r"[0-9]+", part):
            return None
        n = int(part)
        if n > 255:
            return None
        octets.append(n)
    return octets


def _strip_brackets(ip: str) -> str:
    trimmed = js_trim(ip)
    if trimmed.startswith("[") and trimmed.endswith("]"):
        return trimmed[1:-1]
    return trimmed


_PRIVATE_V4 = [
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.0.2.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "224.0.0.0/4",
        "240.0.0.0/4",
    )
]
# Refused by prefix, never by an embedded IPv4 address: a recipe site never needs a
# tunnel or transition address, and refusing the prefix leaves nothing to mis-parse.
_PRIVATE_V6 = [
    ipaddress.ip_network(n)
    for n in (
        "::/96",
        "::ffff:0:0:0/96",
        "100::/64",
        "64:ff9b::/96",
        "64:ff9b:1::/48",
        "2001::/32",
        "2001:db8::/32",
        "2002::/16",
        "fc00::/7",
        "fe80::/10",
        "fec0::/10",
        "ff00::/8",
    )
]


def _private_v4(octets: Sequence[int]) -> bool:
    address = ipaddress.IPv4Address(bytes(octets))
    if str(address) == "255.255.255.255":
        return True
    return any(address in net for net in _PRIVATE_V4)


def _expand_v6(ip: str) -> list[int] | None:
    """``expandIpv6``: eight hextets, an embedded dotted quad allowed."""
    lower = _strip_brackets(ip).lower()
    if not re.fullmatch(r"[0-9a-f:.]+", lower):
        return None

    def segments(raw: list[str]) -> list[str] | None:
        out: list[str] = []
        for seg in raw:
            if "." in seg:
                octets = _parse_ipv4(seg)
                if octets is None:
                    return None
                value = int.from_bytes(bytes(octets))
                out += [format(value >> 16, "x"), format(value & 0xFFFF, "x")]
            elif seg:
                out.append(seg)
        return out

    if "::" in lower:
        head_text, tail_text = lower.split("::")[:2]
        head = segments([s for s in head_text.split(":") if s] if head_text else [])
        tail = segments([s for s in tail_text.split(":") if s] if tail_text else [])
        if head is None or tail is None:
            return None
    else:
        head = segments(lower.split(":"))
        if head is None:
            return None
        tail = []
    missing = 8 - len(head) - len(tail)
    if missing < 0:
        return None
    parts = [*head, *(["0"] * missing), *tail]
    if len(parts) != 8:
        return None
    try:
        return [int(p, 16) for p in parts]
    except ValueError:
        return None


def _private_v6(parts: Sequence[int]) -> bool:
    value = 0
    for part in parts:
        value = (value << 16) | part
    if value >= 1 << 128:
        return True
    address = ipaddress.IPv6Address(value)
    if any(address in net for net in _PRIVATE_V6):
        return True
    if all(p == 0 for p in parts[:5]) and parts[5] == 0xFFFF:
        return _private_v4(
            [parts[6] >> 8, parts[6] & 0xFF, parts[7] >> 8, parts[7] & 0xFF]
        )
    return False


def is_public_address(ip: str) -> bool:
    """``isPublicAddress``: an IPv4 or IPv6 literal outside every refused range."""
    trimmed = _strip_brackets(js_trim(ip))
    if not trimmed:
        return False
    v4 = _parse_ipv4(trimmed)
    if v4 is not None:
        return not _private_v4(v4)
    if ":" in trimmed:
        parts = _expand_v6(trimmed)
        if parts is None:
            return False
        return not _private_v6(parts)
    return False


_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")


def _blocked_hostname(hostname: str) -> bool:
    host = hostname.lower().removesuffix(".")
    if host == "localhost":
        return True
    return any(host in (s[1:],) or host.endswith(s) for s in _BLOCKED_HOST_SUFFIXES)


def url_allowed_for_fetch(url: whatwg_url.Url) -> bool:
    """``urlAllowedForFetch``: https on 443, no credentials, a public host."""
    if url.scheme != "https":
        return False
    if url.username or url.password:
        return False
    if url.port is not None and url.port != 443:
        return False
    host = url.host.lower()
    if _blocked_hostname(host):
        return False
    bare = _strip_brackets(host)
    if _parse_ipv4(bare) is not None or ":" in bare:
        return is_public_address(bare)
    return "." in host


def hostname_allowed_for_list(hostname: str, allowed_hosts: Sequence[str]) -> bool:
    host = hostname.lower()
    return any(
        host == a.lower() or host.endswith(f".{a.lower()}") for a in allowed_hosts
    )


def same_site(a: str, b: str) -> bool:
    """The same host, its ``www.`` twin, or one a subdomain of the other."""

    def strip(host: str) -> str:
        host = host.lower()
        return host[4:] if host.startswith("www.") else host

    x, y = strip(a), strip(b)
    return x == y or x.endswith(f".{y}") or y.endswith(f".{x}")


def memory_fetch_host(hostname: str) -> str:
    """Lowercase, no trailing dot, no leading ``www.``: fetch memory's key."""
    host = js_trim(hostname).lower().removesuffix(".")
    return host[4:] if host.startswith("www.") else host


def parse_url(text: str) -> whatwg_url.Url | None:
    return whatwg_url.parse(text)


@dataclass(frozen=True, slots=True)
class _Redirect:
    """A 3xx's ``Location`` header, as sent."""

    location: str


def join_url(base: whatwg_url.Url, ref: str) -> whatwg_url.Url | None:
    """``new URL(ref, base)`` for a redirect's ``Location`` (``whatwg_url.join``)."""
    return whatwg_url.join(base, ref)


def _with_host(url: whatwg_url.Url, host: str) -> whatwg_url.Url:
    return whatwg_url.Url(
        scheme=url.scheme,
        username=url.username,
        password=url.password,
        host=host,
        port=url.port,
        path=url.path,
        query=url.query,
        fragment=url.fragment,
    )


# ---- robots.txt (``robots-parser``)


@dataclass(frozen=True, slots=True)
class _Rule:
    pattern: str
    allow: bool


def _format_user_agent(user_agent: str) -> str:
    lower = user_agent.lower()
    if lower.startswith("*"):
        return "*"
    match = re.match(r"[a-zA-Z_-]+", lower)
    return match.group(0) if match else ""


def _safe_decode(path: str) -> str:
    def one(match: re.Match[str]) -> str:
        code = int(match.group(0)[1:], 16)
        unreserved = (
            0x41 <= code <= 0x5A
            or 0x61 <= code <= 0x7A
            or 0x30 <= code <= 0x39
            or code in (0x2D, 0x2E, 0x5F, 0x7E)
        )
        return chr(code) if unreserved else match.group(0).upper()

    return re.sub(r"%[0-9a-fA-F]{2}", one, path)


def _normalise_encoding(path: str) -> str:
    try:
        return "".join(
            c if ord(c) < 0x80 else "".join(f"%{b:02X}" for b in c.encode("utf-8"))
            for c in _safe_decode(path)
        )
    except UnicodeEncodeError:
        return path


def _matches(pattern: str, path: str) -> bool:
    has_end = pattern.endswith("$")
    parts = re.sub(r"\$$", "", re.sub(r"\*+", "*", pattern)).split("*")
    if has_end and len(parts) == 1:
        return path == parts[0]
    if not path.startswith(parts[0]):
        return False
    if has_end and not path.endswith(parts[-1]):
        return False
    index = len(parts[0])
    for part in parts[1:]:
        found = path.find(part, index)
        if found < 0:
            return False
        index = found + len(part)
    return True


def parse_robots(contents: str) -> dict[str, list[_Rule]]:
    """The groups of a robots.txt, by formatted user agent."""
    rules: dict[str, list[_Rule]] = {}
    current: list[str] = []
    group_ended = True
    # ``robots-parser`` 3.1.1: the first 2097152 UTF-16 code units, lines split
    # at CR, LF or CRLF only, a comment cut, and each side of the first ``:``
    # trimmed as JS's ``trim()`` trims.
    for raw in re.split(r"\r\n|\r|\n", js_slice(contents, 0, 2097152)):
        line = raw.split("#", 1)[0]
        if ":" not in line:
            continue
        key, value = (js_trim(part) for part in line.split(":", 1))
        if not key:
            continue
        rule = key.lower()
        if rule == "user-agent":
            if group_ended:
                current = []
            if value:
                agent = _format_user_agent(value)
                current.append(agent)
                rules.setdefault(agent, [])
        elif rule in ("allow", "disallow") and value:
            for agent in current:
                rules[agent].append(_Rule(_normalise_encoding(value), rule == "allow"))
        if rule == "user-agent":
            group_ended = False
        elif rule in ("allow", "disallow"):
            group_ended = True
    return rules


def robots_allows(rules: Mapping[str, list[_Rule]], page: whatwg_url.Url) -> bool:
    """``isAllowed(page, "Foodable") !== false``: the longest matching rule wins, and
    on a tie an allow."""
    group = rules.get(_format_user_agent(_ROBOTS_UA))
    if group is None:
        group = rules.get("*")
    path = _normalise_encoding(page.pathname + page.search)
    if path == "/robots.txt":
        return True
    found: _Rule | None = None
    for rule in group or []:
        if not _matches(rule.pattern, path):
            continue
        if (
            found is None
            or len(rule.pattern) > len(found.pattern)
            or (
                len(rule.pattern) == len(found.pattern)
                and rule.allow
                and not found.allow
            )
        ):
            found = rule
    return found is None or found.allow


type _Policy = Literal["allow_all", "disallow_all"] | dict[str, list[_Rule]]


# ---- the network seams


@dataclass(frozen=True, slots=True)
class Request:
    url: str
    headers: Mapping[str, str]
    # The TLS server name when ``url`` names an address, not the host.
    sni_hostname: str | None


@dataclass(slots=True)
class Response:
    status: int
    reason: str
    # Lower-case names.
    headers: Mapping[str, str]
    chunks: AsyncIterator[bytes]
    close: Callable[[], Awaitable[None]] = field(default=lambda: _noop())


async def _noop() -> None:
    return None


type Send = Callable[[Request], Awaitable[Response]]
type Resolve = Callable[[str], Awaitable[list[str]]]


async def default_resolve(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, 443, type=socket.SOCK_STREAM
    )
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def new_client(*, verify: ssl.SSLContext | bool = True) -> httpx.AsyncClient:
    """The fetcher's client. Each fetch sets its own deadline around the request.

    It keeps no idle connection. httpx pools by scheme, host and port, and a pinned
    request's host is the checked address, so a kept connection would carry a later
    request for another server name on that address over the first one's handshake:
    that host's certificate never checked and the wrong SNI sent. Bun's ``fetch``
    with ``tls.serverName`` shakes hands again for each server name; a fresh
    handshake per request does that, at the cost of reusing nothing."""
    return httpx.AsyncClient(
        timeout=None,  # noqa: S113 - each fetch sets its own deadline
        trust_env=False,
        verify=verify,
        limits=httpx.Limits(max_keepalive_connections=0),
    )


_ACCEPT_ENCODING = "gzip, deflate"


def httpx_send(client: httpx.AsyncClient) -> Send:
    """``fetch`` with ``redirect: "manual"`` over one client; the body streams.

    Like ``fetch``, it asks for compressed bodies (``gzip, deflate``; Bun also
    offers ``br`` and ``zstd``), but hands back the raw bytes: ``_read_body``
    inflates them under the size cap, so a small compressed body cannot expand
    past it in memory before the cap is checked."""

    async def send(request: Request) -> Response:
        extensions: dict[str, object] = {}
        if request.sni_hostname is not None:
            extensions["sni_hostname"] = request.sni_hostname
        built = client.build_request(
            "GET",
            request.url,
            headers={"Accept-Encoding": _ACCEPT_ENCODING, **request.headers},
            extensions=extensions,
        )
        response = await client.send(built, stream=True, follow_redirects=False)
        return Response(
            status=response.status_code,
            reason=response.reason_phrase,
            headers={k.lower(): v for k, v in response.headers.items()},
            chunks=response.aiter_raw(),
            close=response.aclose,
        )

    return send


def _media_type(content_type: str) -> str:
    return js_trim(content_type.split(";")[0]).lower() if content_type else ""


# WHATWG Encoding's windows-1252, which ``new TextDecoder("latin1")`` and every
# other latin1 label decode as: 0x80-0x9F are cp1252's punctuation, and the five
# bytes cp1252 leaves undefined (0x81, 0x8D, 0x8F, 0x90, 0x9D) stay U+0081 etc.
_WINDOWS_1252_C1 = {
    byte: ord(char)
    for byte in range(0x80, 0xA0)
    if (char := bytes([byte]).decode("cp1252", errors="ignore"))
}


_CHARSET = re.compile(f"charset=([^{JS_WS_BODY};]+)", re.I | re.A)


def _decode_body(data: bytes, content_type: str) -> str:
    """``decodeBody``: the two labels it reads (both windows-1252 in WHATWG), else
    UTF-8 with its BOM dropped and each bad sequence one U+FFFD."""
    match = _CHARSET.search(content_type.lower())
    charset = match.group(1).replace('"', "").lower() if match else None
    if charset in ("latin1", "iso-8859-1"):
        return data.decode("latin-1").translate(_WINDOWS_1252_C1)
    return data.decode("utf-8-sig", errors="replace")


def _classify(status: int) -> FetchFailure | Literal["ok"]:
    if 200 <= status < 300:
        return "ok"
    if status in (401, 403, 429):
        return "site_refused"
    if status in (404, 410):
        return "not_found"
    return "http_error"


@dataclass(frozen=True, slots=True)
class _Checked:
    addresses: list[str]


async def _resolve_host(host: str, resolve: Resolve) -> _Checked | FetchFailed:
    """Every address the host resolves to, each one checked public."""
    try:
        addresses = await resolve(_strip_brackets(host))
    except Exception as err:
        return FetchFailed("network_error", None, str(err))
    if not addresses:
        return FetchFailed("network_error", None, "No addresses for host")
    for address in addresses:
        if not is_public_address(address):
            return FetchFailed("blocked_address", None, address)
    return _Checked(addresses)


async def _read_body(response: Response, max_bytes: int) -> bytes | FetchFailed:
    length = response.headers.get("content-length")
    if length:
        try:
            size = float(length)
        except ValueError:
            size = math.nan
        if math.isfinite(size) and size > max_bytes:
            return FetchFailed("too_large", None, length)
    coding = _content_coding(response.headers.get("content-encoding", ""))
    if coding is None:
        return FetchFailed(
            "http_error", None, response.headers.get("content-encoding", "")
        )
    inflater = _Inflater(coding) if coding != "identity" else None
    out = bytearray()
    try:
        async for chunk in response.chunks:
            # One byte past the cap is enough to know the page is too large.
            budget = max_bytes - len(out) + 1
            out += chunk if inflater is None else inflater.inflate(chunk, budget)
            if len(out) > max_bytes:
                return FetchFailed("too_large", None, str(len(out)))
        if inflater is not None:
            out += inflater.flush(max_bytes - len(out) + 1)
    except zlib.error as err:
        return FetchFailed("network_error", None, f"bad {coding} body: {err}")
    if len(out) > max_bytes:
        return FetchFailed("too_large", None, str(len(out)))
    return bytes(out)


def _content_coding(header: str) -> str | None:
    """The one coding a body may carry: ``identity``, ``gzip`` or ``deflate``.
    Stacked codings (``gzip, gzip``) and any other coding are refused (None)."""
    codings = [c for c in (js_trim(part).lower() for part in header.split(",")) if c]
    codings = [c for c in codings if c != "identity"]
    if not codings:
        return "identity"
    if len(codings) > 1 or codings[0] not in ("gzip", "deflate"):
        return None
    return codings[0]


class _Inflater:
    """Inflates a gzip or deflate body a chunk at a time, never producing more than
    the caller's budget in one call. A deflate body may be zlib-wrapped or raw, as
    httpx and browsers accept both."""

    def __init__(self, coding: str) -> None:
        self._raw_fallback = coding == "deflate"
        wbits = zlib.MAX_WBITS | 16 if coding == "gzip" else zlib.MAX_WBITS
        self._obj = zlib.decompressobj(wbits)
        self._started = False

    def inflate(self, data: bytes, budget: int) -> bytes:
        if self._obj.eof:
            return b""
        try:
            out = self._obj.decompress(data, budget)
        except zlib.error:
            if not self._raw_fallback or self._started:
                raise
            self._obj = zlib.decompressobj(-zlib.MAX_WBITS)
            out = self._obj.decompress(data, budget)
        self._started = True
        # Output short of the budget means every input byte was consumed; a full
        # budget means the body is over the cap and the caller stops reading.
        return out

    def flush(self, budget: int) -> bytes:
        return b"" if self._obj.eof else self._obj.flush(budget)


class SafeFetcher:
    """``createSafeFetcher``: one per process, so its robots.txt cache persists."""

    def __init__(
        self,
        *,
        send: Send | None = None,
        resolve: Resolve | None = None,
        pin_addresses: bool = True,
        now: Callable[[], float] = time.monotonic,
        robots_ttl_s: float = DEFAULT_ROBOTS_TTL_S,
        default_timeout_s: float = DEFAULT_TIMEOUT_S,
        min_attempt_s: float = DEFAULT_MIN_ATTEMPT_S,
    ) -> None:
        self._send = send
        self._resolve = resolve or default_resolve
        self._pin = pin_addresses
        self._now = now
        self._robots_ttl_s = robots_ttl_s
        self._timeout_s = default_timeout_s
        self._min_attempt_s = min_attempt_s
        self._robots: dict[str, tuple[float, _Policy]] = {}
        self._client: httpx.AsyncClient | None = None

    def _sender(self) -> Send:
        if self._send is not None:
            return self._send
        if self._client is None:
            self._client = new_client()
        return httpx_send(self._client)

    async def _fetch_checked(
        self,
        url: whatwg_url.Url,
        addresses: Sequence[str],
        headers: Mapping[str, str],
        deadline: float,
    ) -> Response:
        """GET ``url`` at one of ``addresses`` (all checked public), not at a second
        DNS answer; each address but the last gets a slice of what is left."""
        send = self._sender()
        bare = _strip_brackets(url.host)
        if not self._pin or _parse_ipv4(bare) is not None or ":" in bare:
            return await send(Request(url.href, headers, None))
        server_name = url.host.removesuffix(".")
        last_error: BaseException | None = None
        for index, address in enumerate(addresses):
            left = len(addresses) - index
            pinned_host = f"[{_strip_brackets(address)}]" if ":" in address else address
            if not is_public_address(pinned_host):
                raise ConnectionRefusedError(
                    "Refusing to connect to a non-public address"
                )
            request = Request(
                _with_host(url, pinned_host).href,
                {**headers, "Host": url.host},
                server_name,
            )
            if left == 1:
                return await send(request)
            remaining = max(0.0, deadline - time.monotonic())
            slice_s = min(remaining, max(self._min_attempt_s, remaining / left))
            try:
                return await asyncio.wait_for(send(request), slice_s)
            except TimeoutError as err:
                last_error = err
            except (httpx.HTTPError, OSError) as err:
                last_error = err
        raise last_error or ConnectionError("no address answered")

    async def _get(
        self,
        start: whatwg_url.Url,
        *,
        accept: Sequence[str] | None,
        timeout_s: float,
        max_bytes: int,
        max_redirects: int,
        enforce_content_type: bool,
        check_robots: bool,
        same_site_as: str | None = None,
        allowed_hosts: Sequence[str] | None = None,
        redirect_allowed: Callable[[whatwg_url.Url], bool] | None = None,
    ) -> FetchOutcome:
        """One GET with its redirects followed by hand, each hop checked."""
        deadline = time.monotonic() + timeout_s
        headers = {
            "User-Agent": foodable_user_agent(),
            "Accept": f"{', '.join(accept)}, */*;q=0.1" if accept else "*/*",
            "Accept-Language": "en",
        }
        current = start
        redirects = 0
        try:
            async with asyncio.timeout_at(
                asyncio.get_running_loop().time() + timeout_s
            ):
                resolved = await _resolve_host(current.host, self._resolve)
                if isinstance(resolved, FetchFailed):
                    return resolved
                while True:
                    try:
                        response = await self._fetch_checked(
                            current, resolved.addresses, headers, deadline
                        )
                    except TimeoutError:
                        raise
                    except Exception as err:
                        return FetchFailed("network_error", None, str(err))
                    try:
                        outcome = await self._answer(
                            response,
                            current,
                            accept=accept,
                            max_bytes=max_bytes,
                            enforce_content_type=enforce_content_type,
                        )
                    finally:
                        with contextlib.suppress(Exception):
                            await response.close()
                    if not isinstance(outcome, _Redirect):
                        return outcome
                    # TS counts the hop before it reads the Location, so a hop past
                    # the cap is too_many_redirects whatever its Location says.
                    redirects += 1
                    if redirects > max_redirects:
                        return FetchFailed(
                            "too_many_redirects", response.status, outcome.location
                        )
                    next_url = join_url(current, outcome.location)
                    if next_url is None:
                        return FetchFailed(
                            "invalid_link", response.status, outcome.location
                        )
                    refused = self._refuse_hop(
                        next_url,
                        response.status,
                        same_site_as=same_site_as,
                        allowed_hosts=allowed_hosts,
                        redirect_allowed=redirect_allowed,
                    )
                    if refused is not None:
                        return refused
                    hop = await _resolve_host(next_url.host, self._resolve)
                    if isinstance(hop, FetchFailed):
                        return FetchFailed(hop.reason, response.status, hop.detail)
                    if check_robots and not await self._robots_allow(next_url):
                        return FetchFailed(
                            "robots_disallowed", response.status, next_url.host
                        )
                    resolved = hop
                    current = next_url
        except TimeoutError:
            return FetchFailed("timeout", None, "deadline")

    def _refuse_hop(
        self,
        next_url: whatwg_url.Url,
        status: int,
        *,
        same_site_as: str | None,
        allowed_hosts: Sequence[str] | None,
        redirect_allowed: Callable[[whatwg_url.Url], bool] | None,
    ) -> FetchFailed | None:
        if next_url.scheme != "https":
            return FetchFailed("invalid_link", status, f"{next_url.scheme}:")
        if not url_allowed_for_fetch(next_url):
            return FetchFailed("invalid_link", status, next_url.href)
        if same_site_as is not None and not same_site(next_url.host, same_site_as):
            # A robots.txt that redirects to another site counts as unreachable.
            return FetchFailed("host_not_allowed", None, next_url.host)
        if redirect_allowed is not None and not redirect_allowed(next_url):
            return FetchFailed("invalid_link", status, next_url.href)
        if allowed_hosts and not hostname_allowed_for_list(
            next_url.host, allowed_hosts
        ):
            return FetchFailed("host_not_allowed", status, next_url.host)
        return None

    async def _answer(
        self,
        response: Response,
        current: whatwg_url.Url,
        *,
        accept: Sequence[str] | None,
        max_bytes: int,
        enforce_content_type: bool,
    ) -> FetchOutcome | _Redirect:
        """The page, a failure, or a redirect's Location, still unread."""
        status = response.status
        if 300 <= status < 400:
            location = response.headers.get("location")
            if not location:
                return FetchFailed("http_error", status, "Redirect without Location")
            return _Redirect(location)
        classified = _classify(status)
        if classified != "ok":
            return FetchFailed(
                classified,
                status,
                response.reason or str(status),
                current.href,
                memory_fetch_host(current.host),
            )
        content_type = response.headers.get("content-type", "")
        if (
            enforce_content_type
            and accept
            and not any(a.lower() == _media_type(content_type) for a in accept)
        ):
            return FetchFailed("bad_content_type", status, content_type)
        body = await _read_body(response, max_bytes)
        if isinstance(body, FetchFailed):
            return FetchFailed(body.reason, status, body.detail)
        return FetchOk(
            current.href, status, content_type, _decode_body(body, content_type)
        )

    async def _robots_policy(self, host: str) -> _Policy:
        key = host.lower()
        cached = self._robots.get(key)
        if cached is not None and cached[0] > self._now():
            return cached[1]
        robots_url = whatwg_url.parse(f"https://{host}/robots.txt")
        outcome: FetchOutcome = (
            FetchFailed("invalid_link", None, host)
            if robots_url is None or not url_allowed_for_fetch(robots_url)
            else await self._get(
                robots_url,
                accept=None,
                timeout_s=self._timeout_s,
                max_bytes=ROBOTS_MAX_BYTES,
                max_redirects=MAX_ROBOTS_REDIRECTS,
                enforce_content_type=False,
                check_robots=False,
                same_site_as=host,
            )
        )
        policy: _Policy
        if isinstance(outcome, FetchFailed):
            policy = (
                "allow_all"
                if outcome.reason == "not_found"
                or (outcome.status is not None and 400 <= outcome.status < 500)
                else "disallow_all"
            )
        elif outcome.status >= 500:
            policy = "disallow_all"
        else:
            policy = parse_robots(outcome.body)
        self._robots[key] = (self._now() + self._robots_ttl_s, policy)
        return policy

    async def _robots_allow(self, url: whatwg_url.Url) -> bool:
        if not url_allowed_for_fetch(url):
            return False
        policy = await self._robots_policy(url.host)
        if policy == "allow_all":
            return True
        if policy == "disallow_all":
            return False
        return robots_allows(policy, url)

    async def robots_allows(self, url: str) -> bool:
        parsed = whatwg_url.parse(url)
        return False if parsed is None else await self._robots_allow(parsed)

    async def fetch_page(
        self,
        url: str,
        *,
        accept: Sequence[str],
        check_robots: bool = True,
        max_bytes: int = DEFAULT_MAX_BYTES,
        timeout_s: float | None = None,
        allowed_hosts: Sequence[str] | None = None,
        redirect_allowed: Callable[[whatwg_url.Url], bool] | None = None,
    ) -> FetchOutcome:
        """``fetchPage``: a public page of one of the ``accept`` media types."""
        start = whatwg_url.parse(url)
        if start is None or not url_allowed_for_fetch(start):
            return FetchFailed("invalid_link", None, url)
        if allowed_hosts and not hostname_allowed_for_list(start.host, allowed_hosts):
            return FetchFailed("host_not_allowed", None, start.host)
        if check_robots and not await self._robots_allow(start):
            return FetchFailed("robots_disallowed", None, start.pathname)
        return await self._get(
            start,
            accept=accept,
            timeout_s=self._timeout_s if timeout_s is None else timeout_s,
            max_bytes=max_bytes,
            max_redirects=MAX_PAGE_REDIRECTS,
            enforce_content_type=True,
            check_robots=check_robots,
            allowed_hosts=allowed_hosts,
            redirect_allowed=redirect_allowed,
        )


class DisabledFetcher(SafeFetcher):
    """The fetcher while the ``recipe-link-reader`` kill switch is off."""

    async def robots_allows(self, url: str) -> bool:
        return False

    async def fetch_page(
        self,
        url: str,
        *,
        accept: Sequence[str],
        check_robots: bool = True,
        max_bytes: int = DEFAULT_MAX_BYTES,
        timeout_s: float | None = None,
        allowed_hosts: Sequence[str] | None = None,
        redirect_allowed: Callable[[whatwg_url.Url], bool] | None = None,
    ) -> FetchOutcome:
        return FetchFailed("network_error", None, "recipe link reader disabled")


_shared: SafeFetcher | None = None


def shared_fetcher() -> SafeFetcher:
    """One process-wide fetcher, so the robots.txt cache persists across imports."""
    global _shared
    if _shared is None:
        _shared = SafeFetcher()
    return _shared
