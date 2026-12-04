"""The public origin a request was made to (a port of ``apps/server/src/url.ts``).

``PUBLIC_ORIGIN``, when set, is the advertised origin and ``X-Forwarded-*`` is
ignored, so a client cannot steer the OAuth metadata URLs. Unset (local dev), the
request's ``X-Forwarded-Proto``/``X-Forwarded-Host`` or ``Host`` win. One function
for the discovery documents, the OAuth router, the ``WWW-Authenticate`` challenge and
the cookie's ``Secure`` rule, so one request never names two servers.
"""

import re
from urllib.parse import urlsplit

from starlette.requests import Request

from foodable_api.core import whatwg_url
from foodable_api.core.config import Settings


def _pinned(public_origin: str | None) -> str | None:
    """``pinnedPublicOrigin``: ``new URL(x).origin`` (scheme and host lowercased, a
    default port dropped, a non-ASCII host in punycode), else, where ``new URL``
    throws, the value with its trailing slashes cut."""
    if not public_origin:
        return None
    url = whatwg_url.parse(public_origin)
    if url is not None:
        port = "" if url.port is None else f":{url.port}"
        return f"{url.scheme}://{url.host}{port}"
    parts = urlsplit(public_origin)
    if parts.scheme.lower() not in whatwg_url.SPECIAL_PORTS and parts.netloc:
        # A scheme the parser here does not read (ws:, ftp:): never a deploy's origin.
        return f"{parts.scheme}://{parts.netloc}"
    return re.sub(r"/+$", "", public_origin)


def base_url(request: Request, settings: Settings) -> str:
    pinned = _pinned(settings.public_origin)
    if pinned:
        return pinned
    proto = request.headers.get("x-forwarded-proto") or "http"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host")
    if host:
        return f"{proto}://{host}"
    return f"{request.url.scheme}://{request.url.netloc}"


def is_https(request: Request, settings: Settings) -> bool:
    """Whether a cookie set on this answer gets ``Secure`` (Q66).

    Exactly when the Bun server added it: the request reached the edge over https
    (``X-Forwarded-Proto: https``) or the public origin is https. A plain-http
    preview (``http://172.17.0.1:8080``, a LAN address) gets no ``Secure``, or the
    browser would drop the cookie and nobody could sign in there.
    """
    return (
        base_url(request, settings).startswith("https://")
        or request.headers.get("x-forwarded-proto") == "https"
    )
