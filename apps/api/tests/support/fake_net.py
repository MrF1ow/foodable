"""A fake network for ``core.safe_fetch``: DNS answers by host and pages by (Host
header, path), and every request it was sent."""

from collections.abc import AsyncIterator, Mapping

from foodable_api.core import safe_fetch
from foodable_api.core.safe_fetch import Request, Response


async def _chunks(body: bytes) -> AsyncIterator[bytes]:
    yield body


def response(
    status: int, body: bytes = b"", headers: Mapping[str, str] | None = None
) -> Response:
    return Response(status, "", dict(headers or {}), _chunks(body))


class FakeNet:
    """DNS answers by host and pages by (Host header, path)."""

    def __init__(
        self,
        dns: Mapping[str, list[str]],
        pages: Mapping[tuple[str, str], Response],
    ) -> None:
        self.dns = dns
        self.pages = pages
        self.sent: list[Request] = []

    async def resolve(self, host: str) -> list[str]:
        return list(self.dns.get(host, []))

    async def send(self, request: Request) -> Response:
        self.sent.append(request)
        url = safe_fetch.parse_url(request.url)
        assert url is not None
        host = request.headers.get("Host", url.host)
        page = self.pages.get((host, url.pathname + url.search))
        return page if page is not None else response(404)

    def fetcher(self) -> safe_fetch.SafeFetcher:
        return safe_fetch.SafeFetcher(send=self.send, resolve=self.resolve)


HTML = {"content-type": "text/html; charset=utf-8"}
