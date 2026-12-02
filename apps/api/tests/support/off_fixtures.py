"""Open Food Facts from canned JSON: no test reaches the network.

The same files the TypeScript recording served (``apps/server/tests/parity/network.ts``):
``product-<barcode>.json`` when there is one, else OFF's "product not found";
``/cgi/search.pl`` answers ``search.json``; every other host is refused the way an
unreachable one is.
"""

import json
import re
from pathlib import Path

import httpx

from foodable_api.core.food_source import OffFoodSource

OFF_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "off"
OFF_HOST = "world.openfoodfacts.org"
_PRODUCT = re.compile(r"/api/v2/product/(\d+)\.json\Z")

# Every request the fixture source answered, for the test that shows no call left.
requests: list[httpx.Request] = []


class NetworkOffError(httpx.ConnectError):
    """A request to any host but the fixtures' Open Food Facts."""


def _answer(request: httpx.Request) -> httpx.Response:
    requests.append(request)
    url = request.url
    if url.host != OFF_HOST:
        raise NetworkOffError(f"tests: network is off ({url.host})", request=request)
    product = _PRODUCT.search(url.path)
    if product:
        path = OFF_DIR / f"product-{product.group(1)}.json"
        if path.is_file():
            return httpx.Response(200, json=json.loads(path.read_text("utf-8")))
        return httpx.Response(
            200, json={"status": 0, "status_verbose": "product not found"}
        )
    if url.path == "/cgi/search.pl":
        body = json.loads((OFF_DIR / "search.json").read_text("utf-8"))
        return httpx.Response(200, json=body)
    raise NetworkOffError(f"tests: no fixture for {url.path}", request=request)


def fixture_source(user_agent: str | None = "Foodable tests") -> OffFoodSource:
    """The real client over a transport that serves the fixtures."""
    return OffFoodSource(user_agent, transport=httpx.MockTransport(_answer))
