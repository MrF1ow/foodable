"""Which address a request comes from, for rate limits and bans (I2, Q58, Q67).

A port of ``apps/server/src/client-ip.ts``: ``CLIENT_IP_SOURCE`` picks the socket
peer, ``X-Real-IP`` or the trusted hop of ``X-Forwarded-For``; behind Cloudflare a
request that carries the origin secret from a Cloudflare address is the
``CF-Connecting-IP`` it names. Behind Caddy the source must be ``x-real-ip``: on the
socket default every visitor is Caddy and they all share one bucket.

One rule is new with the split: the web resolves the browser's address with today's
rules and forwards it to the api as ``X-Foodable-Client-IP``. That header counts only
when the peer is inside ``TRUSTED_PROXY_CIDRS`` (default: the private networks, where
the web and Caddy live); Caddy strips it from what visitors send, and from any other
peer it is ignored. A deploy whose api is reachable through an edge with a private
source address narrows the list to the web's and Caddy's range, or sets ``none``.

The Bun server read ``RAILWAY_ENVIRONMENT_ID`` to default to ``x-real-ip``; the api
reads no platform variable, so the default is the socket and a deploy behind a proxy
sets ``CLIENT_IP_SOURCE`` (I18).
"""

import hashlib
import hmac
import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from starlette.requests import Request

from foodable_api.core.js_text import js_trim

type ClientIpSource = Literal["socket", "x-real-ip", "x-forwarded-for"]

ORIGIN_SECRET_HEADER = "x-foodable-origin-secret"  # noqa: S105 - a header name
FORWARDED_CLIENT_HEADER = "x-foodable-client-ip"
# How the visitor reached the deploy (https or http), as the web saw it; trusted
# from the same peers as FORWARDED_CLIENT_HEADER (core/origin.py's ``is_https``).
FORWARDED_PROTO_HEADER = "x-foodable-client-proto"
MAX_TRUSTED_HOPS = 10
MIN_ORIGIN_SECRET_LEN = 32
_OBSCURED = frozenset({"unknown", "anonymous", "hidden", "redacted"})
_DOTTED_QUAD = re.compile(r"[0-9]{1,3}(\.[0-9]{1,3}){3}")
_HOPS = re.compile(r"[1-9][0-9]*")
_SOURCES: dict[str, ClientIpSource] = {
    "socket": "socket",
    "x-real-ip": "x-real-ip",
    "x-forwarded-for": "x-forwarded-for",
}

# Cloudflare proxy egress ranges, as apps/server/src/cloudflare-ips.ts lists them
# (https://www.cloudflare.com/ips-v4, /ips-v6, fetched 2026-11-08).
CLOUDFLARE_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "173.245.48.0/20",
        "103.21.244.0/22",
        "103.22.200.0/22",
        "103.31.4.0/22",
        "141.101.64.0/18",
        "108.162.192.0/18",
        "190.93.240.0/20",
        "188.114.96.0/20",
        "197.234.240.0/22",
        "198.41.128.0/17",
        "162.158.0.0/15",
        "104.16.0.0/13",
        "104.24.0.0/14",
        "172.64.0.0/13",
        "131.0.72.0/22",
        "2400:cb00::/32",
        "2606:4700::/32",
        "2803:f800::/32",
        "2405:b500::/32",
        "2405:8100::/32",
        "2a06:98c0::/29",
        "2c0f:f248::/32",
    )
)


# The networks a deploy's own services talk over: RFC 1918, carrier-grade NAT
# (some platforms' private networks), unique local IPv6 (Railway's) and loopback.
# Not ``ipaddress``'s ``is_private``: that also counts the documentation ranges.
PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "fc00::/7",
        "::1/128",
    )
)
type Network = ipaddress.IPv4Network | ipaddress.IPv6Network


class ClientIpConfigError(ValueError):
    """A ``CLIENT_IP_*`` variable is not usable; the message never holds a secret."""


@dataclass(frozen=True, slots=True)
class ClientIpConfig:
    source: ClientIpSource = "socket"
    trusted_hops: int = 1
    cloudflare_origin_secret: str | None = field(default=None, repr=False)
    # The peers whose X-Foodable-Client-IP counts (TRUSTED_PROXY_CIDRS, Q58).
    trusted_peers: tuple[Network, ...] = PRIVATE_NETWORKS


def _parse_cidrs(raw: str) -> tuple[Network, ...]:
    if js_trim(raw).lower() == "none":
        return ()
    networks: list[Network] = []
    for part in raw.split(","):
        try:
            networks.append(ipaddress.ip_network(js_trim(part)))
        except ValueError:
            raise ClientIpConfigError(
                "Invalid TRUSTED_PROXY_CIDRS (expected comma-separated CIDR ranges "
                "without host bits, such as 10.0.0.0/8,fd00::/8, or none)"
            ) from None
    return tuple(networks)


def parse_client_ip_config(
    source: str | None,
    hops: str | None,
    cloudflare_origin_secret: str | None,
    trusted_cidrs: str | None = None,
) -> ClientIpConfig:
    """The config from the four variables, already stripped (``core/config.py``)."""
    parsed_source: ClientIpSource = "socket"
    if source:
        found = _SOURCES.get(source.lower())
        if found is None:
            raise ClientIpConfigError(
                "Invalid CLIENT_IP_SOURCE (expected socket, x-real-ip, or x-forwarded-for)"
            )
        parsed_source = found
    trusted_hops = 1
    if hops:
        if not _HOPS.fullmatch(hops):
            raise ClientIpConfigError(
                "Invalid TRUSTED_PROXY_HOPS (expected a positive integer without "
                "leading zeros)"
            )
        trusted_hops = int(hops)
        if trusted_hops > MAX_TRUSTED_HOPS:
            raise ClientIpConfigError(
                f"Invalid TRUSTED_PROXY_HOPS (maximum is {MAX_TRUSTED_HOPS})"
            )
    secret = cloudflare_origin_secret or None
    if secret is not None and len(secret) < MIN_ORIGIN_SECRET_LEN:
        raise ClientIpConfigError(
            f"CLOUDFLARE_ORIGIN_SECRET must be at least {MIN_ORIGIN_SECRET_LEN} "
            "characters when set"
        )
    peers = PRIVATE_NETWORKS if trusted_cidrs is None else _parse_cidrs(trusted_cidrs)
    return ClientIpConfig(parsed_source, trusted_hops, secret, peers)


def _address(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def normalize_ip(raw: str | None) -> str | None:
    """One canonical spelling of an address from a header or a socket, or ``None``.

    Quotes, a ``[v6]:port`` or ``v4:port`` and a zone are stripped; an IPv4-mapped v6
    address is its IPv4 form; v6 is lowercase and compressed (RFC 5952).
    """
    if raw is None:
        return None
    s = js_trim(raw)
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = js_trim(s[1:-1])
    if not s or s.lower() in _OBSCURED:
        return None
    if s.startswith("["):
        close = s.find("]")
        if close == -1:
            return None
        s = s[1:close]
    elif "." in s and ":" in s:
        host = s[: s.rfind(":")]
        if _DOTTED_QUAD.fullmatch(host):
            s = host
    s = s.split("%", 1)[0]
    if not s.isascii():
        return None
    address = _address(s)
    if address is None:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return str(address.ipv4_mapped)
    return str(address)


def _origin_secret_matches(configured: str, provided: str | None) -> bool:
    if provided is None:
        return False
    a = hashlib.sha256(configured.encode()).digest()
    b = hashlib.sha256(js_trim(provided).encode()).digest()
    return hmac.compare_digest(a, b)


def _from_xff(headers: Mapping[str, str], hops: int) -> str | None:
    entries = [
        js_trim(part)
        for part in (headers.get("x-forwarded-for") or "").split(",")
        if js_trim(part)
    ]
    if len(entries) < hops:
        return None
    return normalize_ip(entries[len(entries) - hops])


def is_trusted_peer(peer: str | None, trusted: tuple[Network, ...]) -> bool:
    address = _address(peer) if peer else None
    return address is not None and any(
        address.version == net.version and address in net for net in trusted
    )


def is_cloudflare_ip(ip: str) -> bool:
    norm = normalize_ip(ip)
    address = _address(norm) if norm else None
    if address is None:
        return False
    return any(
        address.version == net.version and address in net for net in CLOUDFLARE_NETWORKS
    )


def resolve_client_ip(
    headers: Mapping[str, str], socket_ip: str | None, config: ClientIpConfig
) -> str:
    """The visitor's normalized address, or ``unknown``.

    ``headers`` is keyed by lowercase name (Starlette's ``Headers`` is).
    """
    socket_norm = normalize_ip(socket_ip)
    if is_trusted_peer(socket_norm, config.trusted_peers):
        forwarded = normalize_ip(headers.get(FORWARDED_CLIENT_HEADER))
        if forwarded is not None:
            return forwarded

    match config.source:
        case "socket":
            resolved = socket_norm
        case "x-real-ip":
            resolved = normalize_ip(headers.get("x-real-ip"))
        case "x-forwarded-for":
            resolved = _from_xff(headers, config.trusted_hops)
    resolved = resolved or socket_norm
    if resolved is None:
        return "unknown"

    secret = config.cloudflare_origin_secret
    if (
        secret
        and is_cloudflare_ip(resolved)
        and _origin_secret_matches(secret, headers.get(ORIGIN_SECRET_HEADER))
    ):
        cf = normalize_ip(headers.get("cf-connecting-ip"))
        if cf:
            return cf
    return resolved


def rate_limit_key_for_ip(ip: str) -> str:
    """What auth limits and bans key on: the IPv4 address, or the IPv6 /64."""
    norm = normalize_ip(ip) if ip != "unknown" else None
    address = _address(norm) if norm else None
    if address is None:
        return "unknown"
    if isinstance(address, ipaddress.IPv4Address):
        return str(address)
    groups = address.exploded.split(":")[:4]
    return ":".join(format(int(g, 16), "x") for g in groups) + "::/64"


def client_ip(request: Request, config: ClientIpConfig) -> str:
    """The request's resolved address, worked out once per request."""
    cached = getattr(request.state, "client_ip", None)
    if isinstance(cached, str):
        return cached
    peer = request.client.host if request.client else None
    resolved = resolve_client_ip(request.headers, peer, config)
    request.state.client_ip = resolved
    return resolved
