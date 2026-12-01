"""core/origin.py: the public origin and the cookie's ``Secure`` rule (Q66)."""

from starlette.requests import Request

from foodable_api.core.origin import base_url, is_https
from tests.support.app import make_settings


def request(headers: dict[str, str], scheme: str = "http") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": scheme,
            "path": "/",
            "query_string": b"",
            "server": ("api.internal", 8080),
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
