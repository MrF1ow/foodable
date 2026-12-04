"""core/origin.py: the public origin and the cookie's ``Secure`` rule (Q66)."""

from starlette.requests import Request

from foodable_api.core.origin import base_url, is_https
from tests.support.app import make_settings
from tests.support.bun_eval import bun_eval


def request(
    headers: dict[str, str], scheme: str = "http", peer: str = "198.51.100.7"
) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": scheme,
            "path": "/",
            "query_string": b"",
            "server": ("api.internal", 8080),
            "client": (peer, 40000),
            "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        }
    )


def test_public_origin_wins_over_forwarded_headers() -> None:
    settings = make_settings(PUBLIC_ORIGIN="https://food.example/app/")
    req = request({"x-forwarded-host": "evil.example", "host": "evil.example"})
    assert base_url(req, settings) == "https://food.example"


def test_without_public_origin_the_forwarded_host_and_proto_win() -> None:
    settings = make_settings()
    req = request(
        {"x-forwarded-proto": "https", "x-forwarded-host": "a.test", "host": "b"}
    )
    assert base_url(req, settings) == "https://a.test"
    assert base_url(request({"host": "localhost:8080"}), settings) == (
        "http://localhost:8080"
    )


def test_secure_only_on_https_and_never_on_a_plain_http_preview() -> None:
    plain = make_settings()
    assert not is_https(request({"host": "172.17.0.1:8080"}), plain)
    assert is_https(request({"host": "x", "x-forwarded-proto": "https"}), plain)
    assert is_https(
        request({"host": "x"}), make_settings(PUBLIC_ORIGIN="https://f.test")
    )
    assert not is_https(
        request({"host": "x"}), make_settings(PUBLIC_ORIGIN="http://f.test")
    )


def test_the_web_says_https_only_from_a_trusted_peer() -> None:
    """A call the web makes for an https visitor keeps ``Secure`` (the web sits on
    the private network); the same header from anyone else counts for nothing."""
    plain = make_settings()
    said = {"host": "api:8080", "x-foodable-client-proto": "https"}
    assert is_https(request(said, peer="10.0.3.4"), plain)
    assert is_https(request(said, peer="::ffff:172.18.0.5"), plain)
    assert not is_https(request(said, peer="198.51.100.7"), plain)
    assert not is_https(
        request(said, peer="10.0.3.4"), make_settings(TRUSTED_PROXY_CIDRS="none")
    )
    assert not is_https(
        request({**said, "x-foodable-client-proto": "http"}, peer="10.0.3.4"), plain
    )


_PUBLIC_ORIGINS = [
    "https://Foodable.Example",
    "HTTPS://FOODABLE.EXAMPLE:443",
    "https://foodable.example:443/",
    "http://Food.Example:80/app/",
    "https://food.example/app/?x=1#y",
    "https://food.example:8443//",
    "https://café.example",
    "https://XN--CAF-DMA.example/",
    "https://[0:0::1]:443/",
    "http://127.1:8080",
    "  https://food.example  ",
    "food.example/",
    "https://exa mple.com/",
]


def test_a_public_origin_is_the_origin_typescript_derives() -> None:
    """``PUBLIC_ORIGIN`` is ``new URL(x).origin`` (scheme and host lowercased, the
    default port dropped, a non-ASCII host in punycode), or the value with trailing
    slashes cut when ``new URL`` refuses it, as ``pinnedPublicOrigin`` reads it."""
    ts = bun_eval(
        'const { getBaseUrl } = await import(server + "/src/url.ts");'
        " return input.map((origin) => {"
        " process.env.PUBLIC_ORIGIN = origin;"
        ' return getBaseUrl(new Request("http://evil.example/x"));'
        " });",
        _PUBLIC_ORIGINS,
    )
    req = request({"host": "evil.example"})
    api = [
        base_url(req, make_settings(PUBLIC_ORIGIN=origin)) for origin in _PUBLIC_ORIGINS
    ]
    assert api == ts
    assert ts[:4] == [
        "https://foodable.example",
        "https://foodable.example",
        "https://foodable.example",
        "http://food.example",
    ]
