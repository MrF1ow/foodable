"""core/auth/oauth.py: the redirect allowlist and PKCE, ``oauth-redirect.test.ts``
ported; the token storage is exercised through the routes (``test_routes.py``)."""

import pytest

from foodable_api.core.auth.oauth import (
    callback_location,
    extra_redirect_uris,
    is_allowed_redirect_uri,
    is_grant_value,
    is_valid_pkce_challenge,
    pkce_s256,
)


def test_extra_redirect_uris_parse_a_comma_separated_list() -> None:
    assert extra_redirect_uris(" https://bot.example/cb ,https://other.example/x ") == (
        "https://bot.example/cb",
        "https://other.example/x",
    )
    assert extra_redirect_uris(None) == ()


@pytest.mark.parametrize(
    "uri",
    [
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
        "https://chatgpt.com/connector_platform_oauth_redirect",
        "http://localhost:3118/callback",
        "http://127.0.0.1:8765/",
        "http://[::1]:9999/oauth/cb",
        "http://localhost:8080/cb?foo=bar",
        "HTTPS://CLAUDE.AI/api/mcp/auth_callback",
        "https://claude.ai:443/api/mcp/auth_callback",
    ],
)
def test_claude_chatgpt_and_loopback_callbacks_are_allowed(uri: str) -> None:
    assert is_allowed_redirect_uri(uri)


def test_an_extra_entry_matches_after_normalization() -> None:
    extra = extra_redirect_uris("https://bot.example/cb")
    assert is_allowed_redirect_uri("https://bot.example/cb", extra)
    assert is_allowed_redirect_uri("https://BOT.example:443/cb", extra)
    assert not is_allowed_redirect_uri("https://bot.example/cb2", extra)


def test_a_chatgpt_connector_callback_is_allowed_only_when_listed_exactly() -> None:
    # Anyone can make a ChatGPT connector: only the owner's own are allowed.
    listed = "https://chatgpt.com/connector/oauth/my-callback-id"
    extra = extra_redirect_uris(listed)
    assert not is_allowed_redirect_uri(listed)
    assert is_allowed_redirect_uri(listed, extra)
    assert not is_allowed_redirect_uri(
        "https://chatgpt.com/connector/oauth/x123", extra
    )


@pytest.mark.parametrize(
    "uri",
    [
        "https://claude.ai.evil.com/api/mcp/auth_callback",
        "https://evilclaude.ai/api/mcp/auth_callback",
        "https://claude.ai/api/mcp/auth_callback/../x",
        "http://claude.ai/api/mcp/auth_callback",
        "http://localhost.evil.com/callback",
        "javascript:alert(1)",
        "https://claude.ai/api/mcp/auth_callback#frag",
        "https://user:pass@claude.ai/api/mcp/auth_callback",
        "https://evil.com/?x=https://claude.ai/api/mcp/auth_callback",
        "https://chatgpt.com/connector/oauth/a/b",
        "https://chatgpt.com/connector/oauth/",
        "https://chatgpt.com/connector/oauth/x123",
        "https://example.com/cb",
        "https://claude.ai/api/mcp/auth_callback?evil=1",
        "not a url",
        "",
    ],
)
def test_lookalike_and_malicious_redirects_are_refused(uri: str) -> None:
    assert not is_allowed_redirect_uri(uri)


# A ChatGPT callback whose dot segments or backslashes leave ``/connector/oauth/``
# once WHATWG resolves them: TS judges the resolved path, so must the api.
ESCAPING_CHATGPT_CALLBACKS = [
    "https://chatgpt.com/connector/oauth/..\\..\\g\\g-attacker",
    "https://chatgpt.com/connector/oauth/%2e%2e\\%2e%2e\\g\\g-attacker",
    "https://chatgpt.com/connector/oauth/..\\..\\share\\abc",
    "https://chatgpt.com/connector/oauth/..",
    "https://chatgpt.com/connector/oauth/%2e%2e",
    "https://chatgpt.com/connector/oauth/.",
]


@pytest.mark.parametrize("uri", ESCAPING_CHATGPT_CALLBACKS)
def test_a_chatgpt_callback_that_resolves_out_of_its_prefix_is_refused(
    uri: str,
) -> None:
    assert not is_allowed_redirect_uri(uri)


# Spellings TS's ``new URL`` accepts, with the callback it then builds for
# ``code=C`` and ``state="s t/é"``, both from running TS in bun 1.4.4.
@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("http://127.1:9/cb", "http://127.0.0.1:9/cb"),
        ("http://0x7f.0.0.1/cb", "http://127.0.0.1/cb"),
        ("http://2130706433/cb", "http://127.0.0.1/cb"),
        ("http://0177.0.0.1/cb", "http://127.0.0.1/cb"),
        ("http://127.0.0.0x1/cb", "http://127.0.0.1/cb"),
        ("http://127.0.0.1./cb", "http://127.0.0.1/cb"),
        ("http://[0:0::1]:9/cb", "http://[::1]:9/cb"),
        (
            "https://claude.ai/api/mcp/./auth_callback",
            "https://claude.ai/api/mcp/auth_callback",
        ),
        (
            "https://claude.ai/api/mcp/x/../auth_callback",
            "https://claude.ai/api/mcp/auth_callback",
        ),
        (
            "https://claude.ai/api\\mcp\\auth_callback",
            "https://claude.ai/api/mcp/auth_callback",
        ),
        (
            " https://claude.ai/api\\mcp\\auth_callback",
            "https://claude.ai/api/mcp/auth_callback",
        ),
        ("http:localhost:9/cb", "http://localhost:9/cb"),
        ("http:/localhost/cb", "http://localhost/cb"),
        ("http:///localhost/cb", "http://localhost/cb"),
        ("http://local%68ost/cb", "http://localhost/cb"),
        ("http://:@localhost/cb", "http://localhost/cb"),
        ("http://localhost:9/c\tb", "http://localhost:9/cb"),
        ("http://localhost:9/a\x00b", "http://localhost:9/a%00b"),
        # Leading and trailing C0 controls and spaces are trimmed.
        (
            "https://claude.ai/api/mcp/auth_callback\n",
            "https://claude.ai/api/mcp/auth_callback",
        ),
    ],
)
def test_what_ts_new_url_accepts_is_allowed_and_called_back_as_ts_spells_it(
    uri: str, expected: str
) -> None:
    assert is_allowed_redirect_uri(uri)
    assert (
        callback_location(uri, "C", "s t/é") == f"{expected}?code=C&state=s+t%2F%C3%A9"
    )


@pytest.mark.parametrize(
    "uri",
    [
        # Not loopback once parsed, as TS's hostname says.
        "http://localhost./cb",
        "http://[::ffff:127.0.0.1]/cb",
        # Not hosts at all: TS's parser fails.
        "http://256.0.0.1/cb",
        "http://1.2.3.4.5/cb",
        "http://local%2fhost/cb",
        "http://[::1%25lo]/cb",
        "http:///",
    ],
)
def test_what_parses_to_no_loopback_host_is_refused(uri: str) -> None:
    assert not is_allowed_redirect_uri(uri)


def test_pkce_challenges_have_the_rfc_7636_shape() -> None:
    assert is_valid_pkce_challenge("a" * 43)
    assert not is_valid_pkce_challenge("a" * 42)
    assert not is_valid_pkce_challenge("a" * 129)
    assert not is_valid_pkce_challenge("not+valid")


def test_a_pkce_challenge_with_a_trailing_newline_is_refused_as_ts_does() -> None:
    # JS's /^...$/ never matches before a final "\n"; Python's "$" does.
    assert not is_valid_pkce_challenge("A" * 43 + "\n")


# What TS's ``new URL(redirectUri)`` plus ``searchParams.set("code"|"state")`` gives,
# computed by running it in bun 1.4.4.
@pytest.mark.parametrize(
    ("redirect_uri", "state", "expected"),
    [
        (
            "http://localhost:9/漢",
            "s",
            "http://localhost:9/%E6%BC%A2?code=CODE-1&state=s",
        ),
        ("http://localhost:9", "s", "http://localhost:9/?code=CODE-1&state=s"),
        ("http://localhost:9/", "s", "http://localhost:9/?code=CODE-1&state=s"),
        (
            "http://127.0.0.1:9999/cb?code=evil&state=evil&x=a+b&code=again",
            "s",
            "http://127.0.0.1:9999/cb?code=CODE-1&state=s&x=a+b",
        ),
        ("http://localhost:9/a b", "s", "http://localhost:9/a%20b?code=CODE-1&state=s"),
        (
            "http://localhost:9/p?q=漢&t=~*'!()$,;:@/?&u=%zz&v=%E6%BC%A2",
            "s",
            "http://localhost:9/p?q=%E6%BC%A2&t=%7E*%27%21%28%29%24%2C%3B%3A%40%2F%3F"
            "&u=%25zz&v=%E6%BC%A2&code=CODE-1&state=s",
        ),
        (
            "http://LOCALHOST:9/Path/./x/../y",
            "s",
            "http://localhost:9/Path/y?code=CODE-1&state=s",
        ),
        (
            "http://localhost:9/x/.%2e/y/%2E",
            "s",
            "http://localhost:9/y/?code=CODE-1&state=s",
        ),
        (
            "http://localhost:9/%7e%zz",
            "s",
            "http://localhost:9/%7e%zz?code=CODE-1&state=s",
        ),
        ("http://[::1]:80/cb", "s", "http://[::1]/cb?code=CODE-1&state=s"),
        ("http://[0:0:0:0:0:0:0:1]:5/cb", "s", "http://[::1]:5/cb?code=CODE-1&state=s"),
        (
            "http://localhost:9/^`{}|\"<>'",
            "s",
            "http://localhost:9/%5E%60%7B%7D|%22%3C%3E'?code=CODE-1&state=s",
        ),
        ("http://localhost:9/cb?", "s", "http://localhost:9/cb?code=CODE-1&state=s"),
        (
            "http://localhost:9/cb?a&&b=",
            "s",
            "http://localhost:9/cb?a=&b=&code=CODE-1&state=s",
        ),
        (
            "http://localhost:9/😀/é",
            "s",
            "http://localhost:9/%F0%9F%98%80/%C3%A9?code=CODE-1&state=s",
        ),
        ("http://localhost:9/a\\b", "s", "http://localhost:9/a/b?code=CODE-1&state=s"),
        (
            "https://claude.ai/api/mcp/auth_callback",
            "s",
            "https://claude.ai/api/mcp/auth_callback?code=CODE-1&state=s",
        ),
        (
            "https://claude.ai:443/api/mcp/auth_callback",
            "s",
            "https://claude.ai/api/mcp/auth_callback?code=CODE-1&state=s",
        ),
        (
            "http://localhost:9/漢",
            "漢 &=+~*'!",
            "http://localhost:9/%E6%BC%A2?code=CODE-1"
            "&state=%E6%BC%A2+%26%3D%2B%7E*%27%21",
        ),
        (
            "http://localhost:9/漢",
            "a\ud800b",
            "http://localhost:9/%E6%BC%A2?code=CODE-1&state=a%EF%BF%BDb",
        ),
    ],
)
def test_the_callback_location_is_what_ts_new_url_spells(
    redirect_uri: str, state: str, expected: str
) -> None:
    location = callback_location(redirect_uri, "CODE-1", state)
    assert location == expected
    assert location.isascii()


def test_s256_is_the_rfc_7636_appendix_b_example() -> None:
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert pkce_s256(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_a_grant_value_is_short_printable_text() -> None:
    assert is_grant_value("abc")
    for bad in ("", "x" * 513, "a\x00b", 5, None):
        assert not is_grant_value(bad)


def test_huge_numbers_in_a_host_or_port_are_judged_without_crashing() -> None:
    # Past Python's 4,300-digit int limit (the parser itself; the allowlist refuses
    # anything this long first): TS refuses the host as an IPv4 overflow and reads the
    # zero-padded port as 9.
    from foodable_api.core import whatwg_url

    assert whatwg_url.parse("http://" + "1" * 5000 + "/cb") is None
    assert whatwg_url.parse("http://0x" + "f" * 5000 + "/cb") is None
    padded = whatwg_url.parse("http://localhost:" + "0" * 5000 + "9/cb")
    assert padded is not None
    assert padded.href == "http://localhost:9/cb"
    assert whatwg_url.parse("http://localhost:" + "9" * 5000 + "/cb") is None


APP_CALLBACKS = (
    "cursor://anysphere.cursor-retrieval/oauth/foodable/callback",
    "vscode://vscode.github-authentication/did-authenticate",
    "myapp://cb",
    "com.example.app:/oauth2redirect",
)


@pytest.mark.parametrize("uri", APP_CALLBACKS)
def test_an_app_callback_listed_in_allowed_redirect_uris_works_as_today(
    uri: str,
) -> None:
    # Expected values from TS: isAllowedRedirectUri(uri, extra) and new URL(uri) with
    # searchParams.set("code", "C") and ("state", "s t").
    assert is_allowed_redirect_uri(uri, APP_CALLBACKS) is True
    assert callback_location(uri, "C", "s t") == f"{uri}?code=C&state=s+t"


def test_an_app_callback_is_matched_exactly_and_only_when_listed() -> None:
    assert is_allowed_redirect_uri(
        "CURSOR://anysphere.cursor-retrieval/oauth/foodable/callback", APP_CALLBACKS
    )
    assert not is_allowed_redirect_uri("cursor://other/cb", APP_CALLBACKS)
    assert not is_allowed_redirect_uri(APP_CALLBACKS[0])
    assert not is_allowed_redirect_uri(APP_CALLBACKS[0] + "?x=1", APP_CALLBACKS)


def test_an_ipv6_loopback_spelled_with_a_dotted_quad_is_refused() -> None:
    # Bun refuses the first two (a WebKit quirk) and allows the third; the api refuses
    # every dotted quad, a narrowing, so it never allows what TS refuses.
    assert is_allowed_redirect_uri("http://[0:0:0:0::0.0.0.1]/cb") is False
    assert is_allowed_redirect_uri("http://[::0:0:0:0:0.0.0.1]/cb") is False
    assert is_allowed_redirect_uri("http://[::0.0.0.1]/cb") is False
    assert is_allowed_redirect_uri("http://[::1]/cb") is True


def test_a_redirect_uri_over_the_length_cap_is_refused_before_parsing() -> None:
    assert is_allowed_redirect_uri("http://localhost/" + "a/" * 520_000) is False
    assert is_allowed_redirect_uri("http://localhost/" + "a" * 4000) is True
