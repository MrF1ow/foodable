"""The safe fetcher refuses every non-public address: as a link, after a redirect,
and when DNS answers with one; it connects only to an address it checked."""

import asyncio
import gzip
import random
import ssl
import subprocess
import tracemalloc
import zlib
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from foodable_api.core import safe_fetch
from foodable_api.core.safe_fetch import FetchFailed, FetchOk
from tests.support.bun_eval import bun_eval
from tests.support.fake_net import HTML, FakeNet, response


@pytest.mark.parametrize(
    "link",
    [
        "https://127.0.0.1/recipe",
        "https://10.1.2.3/recipe",
        "https://192.168.1.1/recipe",
        "https://172.16.0.1/recipe",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::1]/recipe",
        "https://[fe80::1]/recipe",
        "https://[::ffff:127.0.0.1]/recipe",
        "https://[fd00::1]/recipe",
        "https://localhost/recipe",
        "https://printer.local/recipe",
        "https://metadata.google.internal/recipe",
        "http://example.com/recipe",
        "https://user:pw@example.com/recipe",
        "https://example.com:8443/recipe",
        "https://intranet/recipe",
    ],
)
async def test_a_non_public_link_is_refused_before_any_request(link: str) -> None:
    net = FakeNet({}, {})
    outcome = await net.fetcher().fetch_page(link, accept=["text/html"])
    assert isinstance(outcome, FetchFailed)
    assert outcome.reason == "invalid_link"
    assert net.sent == []


@pytest.mark.parametrize(
    "answer",
    [
        ["127.0.0.1"],
        ["10.0.0.5"],
        ["169.254.169.254"],
        ["::1"],
        ["fe80::1"],
        ["93.184.216.34", "192.168.0.10"],
    ],
)
async def test_a_host_that_resolves_to_a_private_address_is_refused(
    answer: list[str],
) -> None:
    net = FakeNet({"food.example": answer}, {})
    outcome = await net.fetcher().fetch_page(
        "https://food.example/soup", accept=["text/html"], check_robots=False
    )
    assert isinstance(outcome, FetchFailed)
    assert outcome.reason == "blocked_address"
    assert net.sent == []


async def test_a_redirect_to_a_private_address_is_refused() -> None:
    net = FakeNet(
        {"food.example": ["93.184.216.34"]},
        {
            ("food.example", "/soup"): response(
                302, headers={"location": "https://169.254.169.254/latest/meta-data/"}
            ),
        },
    )
    outcome = await net.fetcher().fetch_page(
        "https://food.example/soup", accept=["text/html"], check_robots=False
    )
    assert isinstance(outcome, FetchFailed)
    assert outcome.reason == "invalid_link"
    assert len(net.sent) == 1


async def test_a_redirect_to_a_host_that_resolves_privately_is_refused() -> None:
    net = FakeNet(
        {"food.example": ["93.184.216.34"], "evil.example": ["127.0.0.1"]},
        {
            ("food.example", "/soup"): response(
                301, headers={"location": "https://evil.example/admin"}
            ),
        },
    )
    outcome = await net.fetcher().fetch_page(
        "https://food.example/soup", accept=["text/html"], check_robots=False
    )
    assert isinstance(outcome, FetchFailed)
    assert outcome.reason == "blocked_address"
    assert [r.headers.get("Host") for r in net.sent] == ["food.example"]


async def test_a_relative_redirect_is_followed_on_the_same_checked_host() -> None:
    net = FakeNet(
        {"food.example": ["93.184.216.34"]},
        {
            ("food.example", "/old"): response(302, headers={"location": "/new?x=1"}),
            ("food.example", "/new?x=1"): response(200, b"<p>soup</p>", HTML),
        },
    )
    outcome = await net.fetcher().fetch_page(
        "https://food.example/old", accept=["text/html"], check_robots=False
    )
    assert isinstance(outcome, FetchOk)
    assert outcome.url == "https://food.example/new?x=1"
    assert outcome.body == "<p>soup</p>"


async def test_the_connection_is_pinned_to_the_checked_address() -> None:
    net = FakeNet(
        {"food.example": ["93.184.216.34"]},
        {("food.example", "/soup"): response(200, b"ok", HTML)},
    )
    outcome = await net.fetcher().fetch_page(
        "https://food.example/soup", accept=["text/html"], check_robots=False
    )
    assert isinstance(outcome, FetchOk)
    (request,) = net.sent
    assert request.url == "https://93.184.216.34/soup"
    assert request.headers["Host"] == "food.example"
    assert request.sni_hostname == "food.example"


async def test_too_many_redirects_stop() -> None:
    pages = {
        ("food.example", f"/{i}"): response(302, headers={"location": f"/{i + 1}"})
        for i in range(10)
    }
    net = FakeNet({"food.example": ["93.184.216.34"]}, pages)
    outcome = await net.fetcher().fetch_page(
        "https://food.example/0", accept=["text/html"], check_robots=False
    )
    assert isinstance(outcome, FetchFailed)
    assert outcome.reason == "too_many_redirects"
    assert len(net.sent) == safe_fetch.MAX_PAGE_REDIRECTS + 1


_TS_REDIRECT_CHAIN = """
const { createSafeFetcher } = await import(server + "/src/fetch-safe.ts");
const out = [];
for (const [hops, last] of input) {
    const fetcher = createSafeFetcher({
        pinAddresses: false,
        resolve: async () => ["93.184.216.34"],
        fetch: async (request) => {
            const n = Number(new URL(String(request)).pathname.slice(1) || "0");
            if (n < hops) {
                const location = n + 1 === hops ? last : `/${n + 1}`;
                return new Response(null, { status: 302, headers: { location } });
            }
            return new Response("<html></html>", {
                headers: { "content-type": "text/html" },
            });
        },
    });
    const page = await fetcher.fetchPage("https://food.example/0", {
        accept: ["text/html"],
        checkRobots: false,
    });
    out.push(page.ok ? ["ok", page.status] : [page.reason, page.status]);
}
return out;
"""


def test_a_redirect_past_the_cap_is_counted_before_its_location_is_read() -> None:
    """TS counts a hop before it parses the hop's Location: a fourth redirect is
    too_many_redirects even when its Location is no web link."""
    lasts = ["ftp://x.example/", "https://exa mple.com/", "mailto:a@b",
             "http://x.example/", "/d", "https://[::1"]  # fmt: skip
    cases: list[tuple[int, str]] = [
        (hops, last)
        for hops in range(1, safe_fetch.MAX_PAGE_REDIRECTS + 2)
        for last in lasts
    ]
    expected = bun_eval(_TS_REDIRECT_CHAIN, [list(c) for c in cases])

    async def ours() -> list[list[Any]]:
        out: list[list[Any]] = []
        for hops, last in cases:
            pages = {
                ("food.example", f"/{n}"): response(
                    302, headers={"location": last if n + 1 == hops else f"/{n + 1}"}
                )
                for n in range(hops)
            }
            pages["food.example", f"/{hops}"] = response(200, b"<html></html>", HTML)
            pages["food.example", "/d"] = response(200, b"<html></html>", HTML)
            net = FakeNet({"food.example": ["93.184.216.34"]}, pages)
            page = await net.fetcher().fetch_page(
                "https://food.example/0", accept=["text/html"], check_robots=False
            )
            out.append(
                ["ok", page.status]
                if isinstance(page, FetchOk)
                else [page.reason, page.status]
            )
        return out

    got = asyncio.run(ours())
    assert got == expected
    assert ["too_many_redirects", 302] in expected
    assert ["invalid_link", 302] in expected


async def test_robots_txt_is_honoured_for_the_foodable_agent() -> None:
    robots = b"User-agent: *\nAllow: /\n\nUser-agent: Foodable\nDisallow: /private\n"
    net = FakeNet(
        {"food.example": ["93.184.216.34"]},
        {
            ("food.example", "/robots.txt"): response(
                200, robots, {"content-type": "text/plain"}
            ),
            ("food.example", "/private/soup"): response(200, b"x", HTML),
            ("food.example", "/soup"): response(200, b"y", HTML),
        },
    )
    fetcher = net.fetcher()
    refused = await fetcher.fetch_page(
        "https://food.example/private/soup", accept=["text/html"]
    )
    assert isinstance(refused, FetchFailed)
    assert refused.reason == "robots_disallowed"
    allowed = await fetcher.fetch_page(
        "https://food.example/soup", accept=["text/html"]
    )
    assert isinstance(allowed, FetchOk)
    # robots.txt was read once and cached.
    paths = [safe_fetch.parse_url(r.url).pathname for r in net.sent]  # type: ignore[union-attr]
    assert paths.count("/robots.txt") == 1


@pytest.mark.parametrize(
    ("status", "allowed"), [(404, True), (403, True), (500, False), (503, False)]
)
async def test_an_unreadable_robots_txt(status: int, allowed: bool) -> None:
    net = FakeNet(
        {"food.example": ["93.184.216.34"]},
        {("food.example", "/robots.txt"): response(status)},
    )
    assert await net.fetcher().robots_allows("https://food.example/soup") is allowed


async def test_a_body_over_the_cap_is_too_large() -> None:
    net = FakeNet(
        {"food.example": ["93.184.216.34"]},
        {("food.example", "/big"): response(200, b"x" * 200, HTML)},
    )
    outcome = await net.fetcher().fetch_page(
        "https://food.example/big",
        accept=["text/html"],
        check_robots=False,
        max_bytes=100,
    )
    assert isinstance(outcome, FetchFailed)
    assert outcome.reason == "too_large"


_ZEROS = bytes(64 * 1024 * 1024)
_BOMBS: dict[str, Callable[[], bytes]] = {
    "gzip": lambda: gzip.compress(_ZEROS, 9),
    "deflate": lambda: zlib.compress(_ZEROS, 9),
    "gzip, gzip": lambda: gzip.compress(gzip.compress(_ZEROS, 9), 9),
}


async def _fetch_bomb(coding: str, body: bytes) -> tuple[FetchFailed, int]:
    net = FakeNet(
        {"food.example": ["93.184.216.34"]},
        {
            ("food.example", "/bomb"): response(
                200, body, {**HTML, "content-encoding": coding}
            )
        },
    )
    tracemalloc.start()
    try:
        outcome = await net.fetcher().fetch_page(
            "https://food.example/bomb", accept=["text/html"], check_robots=False
        )
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert isinstance(outcome, FetchFailed)
    return outcome, peak


@pytest.mark.parametrize("coding", ["gzip", "deflate"])
async def test_a_compressed_bomb_is_too_large_without_being_inflated(
    coding: str,
) -> None:
    body = _BOMBS[coding]()
    assert len(body) < 128 * 1024
    outcome, peak = await _fetch_bomb(coding, body)
    assert outcome.reason == "too_large"
    # The 3 MB cap plus one inflate call's output, never the 64 MB page.
    assert peak < 16 * 1024 * 1024


async def test_a_double_gzip_bomb_is_refused_without_being_inflated() -> None:
    body = _BOMBS["gzip, gzip"]()
    assert len(body) < 128 * 1024
    outcome, peak = await _fetch_bomb("gzip, gzip", body)
    assert outcome.reason == "http_error"
    assert peak < 16 * 1024 * 1024


@pytest.mark.parametrize("coding", ["br", "zstd", "gzip, deflate", "compress"])
async def test_a_body_in_an_unsupported_or_stacked_coding_is_refused(
    coding: str,
) -> None:
    outcome, _ = await _fetch_bomb(coding, b"<html></html>")
    assert outcome.reason == "http_error"


async def test_a_raw_deflate_body_is_read() -> None:
    squeezer = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    body = squeezer.compress(_RECIPE_PAGE) + squeezer.flush()
    net = FakeNet(
        {"food.example": ["93.184.216.34"]},
        {
            ("food.example", "/soup"): response(
                200, body, {**HTML, "content-encoding": "deflate"}
            )
        },
    )
    page = await net.fetcher().fetch_page(
        "https://food.example/soup", accept=["text/html"], check_robots=False
    )
    assert isinstance(page, FetchOk)
    assert page.body == _RECIPE_PAGE.decode()


async def test_a_wrong_content_type_is_refused() -> None:
    net = FakeNet(
        {"food.example": ["93.184.216.34"]},
        {("food.example", "/x"): response(200, b"{}", {"content-type": "image/png"})},
    )
    outcome = await net.fetcher().fetch_page(
        "https://food.example/x", accept=["text/html"], check_robots=False
    )
    assert isinstance(outcome, FetchFailed)
    assert outcome.reason == "bad_content_type"


@pytest.mark.parametrize(
    ("address", "public"),
    [
        ("8.8.8.8", True),
        ("2606:4700::1111", True),
        ("0.0.0.0", False),
        ("100.64.0.1", False),
        ("198.18.0.1", False),
        ("224.0.0.1", False),
        ("255.255.255.255", False),
        ("::", False),
        ("::ffff:10.0.0.1", False),
        ("64:ff9b::a00:1", False),
        ("2002::1", False),
        ("2001:db8::1", False),
        ("ff02::1", False),
        ("not an ip", False),
    ],
)
def test_is_public_address(address: str, public: bool) -> None:
    assert safe_fetch.is_public_address(address) is public


def test_robots_longest_rule_wins_and_allow_wins_a_tie() -> None:
    rules = safe_fetch.parse_robots(
        "User-agent: foodable\nDisallow: /a\nAllow: /a/b\nDisallow: /c$\nAllow: /d\n"
        "Disallow: /d\n"
    )

    def allowed(path: str) -> bool:
        url = safe_fetch.parse_url(f"https://x.example{path}")
        assert url is not None
        return safe_fetch.robots_allows(rules, url)

    assert not allowed("/a/x")
    assert allowed("/a/b/c")
    assert not allowed("/c")
    assert allowed("/c/d")
    assert allowed("/d")
    assert allowed("/robots.txt")


_RECIPE_PAGE = (
    b'<html><script type="application/ld+json">{"@type":"Recipe","name":"Soup"}'
    b"</script>" + b"<p>soup</p>" * 200 + b"</html>"
)
_ROBOTS = b"User-agent: Foodable\nDisallow: /private\n"
_COMPRESS: dict[str, Callable[[bytes], bytes]] = {
    "gzip": gzip.compress,
    "deflate": zlib.compress,
}


async def _compressing_server(
    encoding: str,
) -> tuple[asyncio.Server, int, list[str]]:
    """A real HTTP server on loopback that answers every page compressed with
    ``encoding`` when the request accepts it, and records each Accept-Encoding."""
    accepted: list[str] = []

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
        path = head.split(" ", 2)[1]
        headers = {
            name.strip().lower(): value.strip()
            for name, _, value in (
                line.partition(":") for line in head.split("\r\n")[1:]
            )
            if name
        }
        accept_encoding = headers.get("accept-encoding", "")
        accepted.append(accept_encoding)
        if path == "/robots.txt":
            body, content_type = _ROBOTS, "text/plain"
        else:
            body, content_type = _RECIPE_PAGE, "text/html; charset=utf-8"
        extra = ""
        if encoding in accept_encoding:
            body = _COMPRESS[encoding](body)
            extra = f"Content-Encoding: {encoding}\r\n"
        writer.write(
            (
                f"HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\n{extra}"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
            ).encode()
            + body
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1], accepted


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
async def test_a_compressed_page_and_its_robots_txt_are_read_decoded(
    encoding: str,
) -> None:
    server, port, accepted = await _compressing_server(encoding)
    async with server, httpx.AsyncClient(timeout=None, trust_env=False) as client:  # noqa: S113
        real = safe_fetch.httpx_send(client)

        async def to_loopback(request: safe_fetch.Request) -> safe_fetch.Response:
            # The pinned public address stands for this loopback server.
            url = request.url.replace(
                "https://93.184.216.34", f"http://127.0.0.1:{port}"
            )
            return await real(safe_fetch.Request(url, request.headers, None))

        async def resolve(host: str) -> list[str]:
            return ["93.184.216.34"]

        fetcher = safe_fetch.SafeFetcher(send=to_loopback, resolve=resolve)
        page = await fetcher.fetch_page(
            "https://food.example/soup", accept=["text/html"]
        )
        assert isinstance(page, FetchOk)
        assert page.body == _RECIPE_PAGE.decode()
        # robots.txt came compressed too, and its Disallow still holds.
        refused = await fetcher.fetch_page(
            "https://food.example/private/soup", accept=["text/html"]
        )
        assert isinstance(refused, FetchFailed)
        assert refused.reason == "robots_disallowed"
        # The cap counts the decoded page, as fetch's body reader does: the
        # compressed page is far under it, the page itself over it.
        assert len(_COMPRESS[encoding](_RECIPE_PAGE)) < 1000 < len(_RECIPE_PAGE)
        capped = await fetcher.fetch_page(
            "https://food.example/soup", accept=["text/html"], max_bytes=1000
        )
        assert isinstance(capped, FetchFailed)
        assert capped.reason == "too_large"
    assert all(encoding in sent for sent in accepted)


_TS_DECODE = """
const src = server + "/src";
const { createSafeFetcher } = await import(src + "/fetch-safe.ts");
const out = [];
for (const [hex, type] of input) {
    const bytes = Uint8Array.from(hex.match(/../g) ?? [], (h) => parseInt(h, 16));
    const fetcher = createSafeFetcher({
        pinAddresses: false,
        resolve: async () => ["93.184.216.34"],
        fetch: async () => new Response(bytes, { headers: { "content-type": type } }),
    });
    const page = await fetcher.fetchPage("https://food.example/soup", {
        accept: ["text/html"],
        checkRobots: false,
    });
    out.push(page.ok ? page.body : `failed:${page.reason}`);
}
return out;
"""

# Every label the fetcher reads a charset from, and ones it reads as UTF-8.
_CHARSET_TYPES = [
    "text/html; charset=latin1",
    "text/html; charset=ISO-8859-1",
    'text/html; charset="iso-8859-1"',
    "text/html;charset=Latin1",
    "text/html; charset=windows-1252",
    "text/html; charset=us-ascii",
    "text/html; charset=ascii",
    "text/html; charset=utf-8",
    "text/html; charset=UTF8",
    "text/html",
    # JS's ``\\s`` stops the label at NBSP but not at U+0085 or U+001C.
    "text/html; charset=latin1\u00a0",
    "text/html; charset=latin1\u0085",
    "text/html; charset=latin1\u001c",
]

_BYTE_INPUTS = [
    bytes(range(256)),
    bytes([0x92, 0x80, 0x93, 0x94, 0x96, 0x85]),
    bytes([0x81, 0x8D, 0x8F, 0x90, 0x9D]),
    b"\xef\xbb\xbfcaf\xc3\xa9",
    b"\xef\xbb\xbf\xef\xbb\xbfx",
    b"\xf0\x80\x80a",
    b"\xed\xa0\x80b",
    b"\xc0\xafc",
    b"\xf4\x90\x80\x80d",
    b"\xe2\x82",
    b"\xf0\x9f\x8d\x8bend\xf0\x9f",
    "Crème brûlée \u2013 “easy” €5".encode(),
    "Crème brûlée \u2013 “easy” €5".encode("cp1252"),
]


def test_a_page_is_decoded_as_typescripts_text_decoder_decodes_it() -> None:
    cases = [(data, ct) for data in _BYTE_INPUTS for ct in _CHARSET_TYPES]
    expected = bun_eval(_TS_DECODE, [[data.hex(), ct] for data, ct in cases])

    async def ours() -> list[str]:
        out: list[str] = []
        for data, ct in cases:
            net = FakeNet(
                {"food.example": ["93.184.216.34"]},
                {("food.example", "/soup"): response(200, data, {"content-type": ct})},
            )
            page = await net.fetcher().fetch_page(
                "https://food.example/soup", accept=["text/html"], check_robots=False
            )
            out.append(
                page.body if isinstance(page, FetchOk) else f"failed:{page.reason}"
            )
        return out

    got = asyncio.run(ours())
    diffs = [
        (data.hex(), ct, want, have)
        for (data, ct), want, have in zip(cases, expected, got, strict=True)
        if want != have
    ]
    assert diffs == []


async def test_an_idn_host_is_resolved_and_checked_as_its_punycode_name() -> None:
    net = FakeNet(
        {
            "xn--bcher-kva.example": ["10.0.0.7"],
            "xn--caf-dma.example": ["93.184.216.34"],
        },
        {("xn--caf-dma.example", "/soup"): response(200, b"ok", HTML)},
    )
    private = await net.fetcher().fetch_page(
        "https://bücher.example/soup", accept=["text/html"], check_robots=False
    )
    assert isinstance(private, FetchFailed)
    assert private.reason == "blocked_address"
    public = await net.fetcher().fetch_page(
        "https://CAFÉ.example/soup", accept=["text/html"], check_robots=False
    )
    assert isinstance(public, FetchOk)
    assert public.url == "https://xn--caf-dma.example/soup"
    assert [r.headers["Host"] for r in net.sent] == ["xn--caf-dma.example"]


def _certificates(directory: Path, names: Sequence[str]) -> tuple[Path, Path, Path]:
    """A throwaway CA and a server certificate valid for ``names`` only."""

    def openssl(*args: str) -> None:
        subprocess.run(
            ["openssl", *args], cwd=directory, check=True, capture_output=True
        )

    curve = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
    openssl(
        "req", "-x509", *curve, "-keyout", "ca.key", "-out", "ca.pem", "-days", "2",
        "-subj", "/CN=foodable test CA",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
    )  # fmt: skip
    openssl(
        "req", *curve, "-keyout", "leaf.key", "-out", "leaf.csr", "-subj", "/CN=leaf"
    )  # fmt: skip
    (directory / "leaf.ext").write_text(
        "basicConstraints=CA:FALSE\n"
        "authorityKeyIdentifier=keyid\n"
        "keyUsage=critical,digitalSignature\n"
        "extendedKeyUsage=serverAuth\n"
        f"subjectAltName={','.join(f'DNS:{name}' for name in names)}\n"
    )
    openssl(
        "x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
        "-CAcreateserial", "-out", "leaf.pem", "-days", "2", "-extfile", "leaf.ext",
    )  # fmt: skip
    return directory / "ca.pem", directory / "leaf.pem", directory / "leaf.key"


async def _tls_server(
    certificate: Path, key: Path
) -> tuple[asyncio.Server, int, list[str]]:
    """A keep-alive HTTPS server on loopback that answers each request with the
    Host it was sent and the server name its connection's handshake carried."""
    names: dict[int, str | None] = {}
    handshakes: list[str] = []
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)

    def on_server_name(
        sock: ssl.SSLObject | ssl.SSLSocket, name: str | None, _: ssl.SSLContext
    ) -> None:
        names[id(sock)] = name
        handshakes.append(name or "")

    context.sni_callback = on_server_name

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        sni = names.get(id(writer.get_extra_info("ssl_object")))
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
                host = next(
                    line.split(":", 1)[1].strip()
                    for line in head.split("\r\n")
                    if line.lower().startswith("host:")
                )
                body = f"host={host} sni={sni}".encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=context)
    return server, server.sockets[0].getsockname()[1], handshakes


async def _send_as(send: safe_fetch.Send, port: int, server_name: str) -> str:
    answer = await send(
        safe_fetch.Request(
            f"https://127.0.0.1:{port}/", {"Host": server_name}, server_name
        )
    )
    try:
        return b"".join([chunk async for chunk in answer.chunks]).decode()
    finally:
        await answer.close()


async def test_a_second_server_name_on_one_address_gets_its_own_checked_handshake(
    tmp_path: Path,
) -> None:
    # Bun's fetch with tls.serverName shakes hands again for another server name,
    # so a pinned request never rides a connection made for a different host.
    ca, certificate, key = _certificates(tmp_path, ["a.test"])
    server, port, handshakes = await _tls_server(certificate, key)
    trust = ssl.create_default_context(cafile=str(ca))
    async with server, safe_fetch.new_client(verify=trust) as client:
        send = safe_fetch.httpx_send(client)
        assert await _send_as(send, port, "a.test") == "host=a.test sni=a.test"
        # b.test's certificate is checked, and a.test's does not cover it.
        with pytest.raises(httpx.ConnectError, match=r"b\.test"):
            await _send_as(send, port, "b.test")
    assert handshakes == ["a.test", "b.test"]

    both = tmp_path / "both"
    both.mkdir()
    ca, certificate, key = _certificates(both, ["a.test", "b.test"])
    server, port, handshakes = await _tls_server(certificate, key)
    trust = ssl.create_default_context(cafile=str(ca))
    async with server, safe_fetch.new_client(verify=trust) as client:
        send = safe_fetch.httpx_send(client)
        assert await _send_as(send, port, "a.test") == "host=a.test sni=a.test"
        assert await _send_as(send, port, "b.test") == "host=b.test sni=b.test"
        assert await _send_as(send, port, "a.test") == "host=a.test sni=a.test"
    assert handshakes[:2] == ["a.test", "b.test"]


# ---- robots.txt read as ``robots-parser`` 3.1.1 reads it

_TS_ROBOTS = """
const robotsParser = (await import("robots-parser")).default;
return input.map(([body, pages]) => {
    const parser = robotsParser("https://example.com", body);
    return [
        Object.entries(parser._rules).map(([agent, rules]) => [
            agent, rules.map((r) => [r.pattern, r.allow]),
        ]),
        pages.map(
            (page) => parser.isAllowed("https://example.com" + page, "Foodable") !== false,
        ),
    ];
});
"""

# What JS's trim() takes and Python's strip() does not, and the other way round.
_ROBOTS_SPACES = [
    chr(c)
    for c in (
        0x09, 0x0B, 0x0C, 0x1C, 0x1D, 0x1E, 0x1F, 0x20, 0x85, 0xA0, 0x180E, 0x2000,
        0x200B, 0x2028, 0x2029, 0x3000, 0xFEFF,
    )
]  # fmt: skip
_ROBOTS_PAGES = ["/", "/a", "/a/b", "/private/x", "/p7", "/x.pdf", "/~x"]


def _robots_body(rng: random.Random) -> str:
    keys = ["User-agent", "user-agent", "Disallow", "allow", "Crawl-delay", "Sitemap"]
    values = {
        "user-agent": ["Foodable", "*", "foodable/1.0", "Googlebot", ""],
        "disallow": ["/", "/a", "/private", "/*.pdf$", "/p7", "", "/%7Ex"],
        "allow": ["/a/b", "/", "/private/x", ""],
        "crawl-delay": ["5"],
        "sitemap": ["https://example.com/s.xml"],
    }
    lines: list[str] = []
    for _ in range(rng.randint(1, 10)):
        key = rng.choice(keys)
        value = rng.choice(values[key.lower()])

        def pad() -> str:
            return "".join(rng.choice(_ROBOTS_SPACES) for _ in range(rng.randint(0, 2)))

        line = f"{pad()}{key}{pad()}:{pad()}{value}{pad()}"
        line += rng.choice(["", "", " # note", "#", f"{pad()}#x"])
        lines.append(rng.choice(["", "#", line, line, line]))
    newline = rng.choice(["\n", "\r\n", "\r", "\n\r", "\x85", chr(0x2028)])
    body = newline.join(lines)
    return rng.choice(["", "﻿"]) + body


def test_a_robots_txt_is_read_as_robots_parser_reads_it() -> None:
    rng = random.Random(1185)  # noqa: S311 - a repeatable corpus, not a secret
    bodies = [_robots_body(rng) for _ in range(600)]
    bodies += [
        "﻿User-agent: Foodable\nDisallow: /private",
        "﻿﻿User-agent: Foodable\nDisallow: /private",
        "User-agent: Foodable\x1c\nDisallow: /private\x85",
        "\x1fUser-agent: Foodable\r\nDisallow:\x1c/private",
        "User-agent: *\r\rDisallow: /a\r\n\nAllow: /a/b # mine",
        # Cut at 2097152 UTF-16 code units, not code points.
        "🍲" * 1_048_000
        + "\n"
        + "".join(f"User-agent: *\nDisallow: /p{i}\n" for i in range(200)),
    ]
    cases = [[body, _ROBOTS_PAGES] for body in bodies]
    expected = bun_eval(_TS_ROBOTS, cases)

    def ours(body: str) -> list[Any]:
        rules = safe_fetch.parse_robots(body)
        groups = [[a, [[r.pattern, r.allow] for r in rs]] for a, rs in rules.items()]
        allowed: list[bool] = []
        for page in _ROBOTS_PAGES:
            url = safe_fetch.parse_url(f"https://example.com{page}")
            assert url is not None
            allowed.append(safe_fetch.robots_allows(rules, url))
        return [groups, allowed]

    diffs = [
        (body[:80], want, have)
        for body, want in zip(bodies, expected, strict=True)
        if (have := ours(body)) != want
    ]
    assert diffs == []


# ---- a redirect's Location, joined as ``new URL(location, current)``

_TS_JOIN = """
return input.map(([ref, base]) => {
    try {
        const url = new URL(ref, base);
        return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
    } catch {
        return null;
    }
});
"""

_JOIN_BASES = [
    "https://example.com/a/b/c?x=1#f",
    "https://example.com/",
    "https://user:pw@example.com:8443/a/",
    "http://example.com/a/b",
]
# Known tricky references, then pieces put together at random.
_JOIN_REFS = [
    "/x?q=a\\b", "x\\y", "https://other.com/p?q=a\\b#fr\\ag", "//evil.com/x", "../z",
    "?only=1", "#frag", "https:foo", "https:/foo", "https:///evil.com/", "  /sp ace ",
    "/a b?c d#e f", "/%zz", "/\\evil.com", "\\\\evil.com\\x", "/a/../../b", "/a/./b",
    "https://EXAMPLE.com:443/x", "https://example.com:8443/x", "/ü?ü#ü",
    "http://example.com/x", "/x?a=%", "/p;a=b", "/a\tb", "https://a.com\\@b.com/",
    "https://a.com?x=\\y", "http:foo", "http:/foo", "HTTPS:Foo", "https:", "", "?",
    "#", "..", ".", "./", "a/..", "%2e%2E/x", "https:\\\\evil.com", "https:/\\evil.com",
    "\\/evil.com", "/\\", "mailto:x@y", "ftp://x/y", "ws:foo", "javascript:alert(1)",
    "\x00\x1f /x \x01", "x?y#z?w#v", "/a?b\\c#d\\e", "q:/x", "1:2", "a+b:c", "./a:b",
]  # fmt: skip
_JOIN_PIECES = [
    "/", "\\", "//", "\\\\", "?", "#", ".", "..", "%2e", "a", "b c", "ü", "https:",
    "http:", "x.com", "@", ":", "\t", "\n", ";", "%41", "\x7f", "'", '"',
]  # fmt: skip


def test_a_redirect_location_is_joined_as_new_url_joins_it() -> None:
    rng = random.Random(1186)  # noqa: S311 - a repeatable corpus, not a secret
    refs = list(_JOIN_REFS) + [
        "".join(rng.choice(_JOIN_PIECES) for _ in range(rng.randint(1, 6)))
        for _ in range(1500)
    ]
    cases = [[ref, base] for ref in refs for base in _JOIN_BASES]
    expected = bun_eval(_TS_JOIN, cases)

    def ours(ref: str, base: str) -> str | None:
        parsed = safe_fetch.parse_url(base)
        assert parsed is not None
        joined = safe_fetch.join_url(parsed, ref)
        return None if joined is None else joined.href

    diffs = [
        (ref, base, want, have)
        for (ref, base), want in zip(cases, expected, strict=True)
        if (have := ours(ref, base)) != want
    ]
    assert diffs == []
