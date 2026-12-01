"""core/client_ip.py: who a request is from, for rate limits and bans.

The cases of ``apps/server/src/client-ip.test.ts``, plus the two rules the split adds:
the web's ``X-Foodable-Client-IP`` counts only from a peer in ``TRUSTED_PROXY_CIDRS``
(default: the private networks; Q58, Q67), and behind Caddy ``CLIENT_IP_SOURCE`` must
be ``x-real-ip`` or every visitor shares Caddy's address (Risks, "Auth regressions").
"""

import pytest

from foodable_api.core.client_ip import (
    ClientIpConfig,
    ClientIpConfigError,
    is_cloudflare_ip,
    normalize_ip,
    parse_client_ip_config,
    rate_limit_key_for_ip,
    resolve_client_ip,
)
from foodable_api.core.config import ConfigError, Settings

SECRET = "0123456789abcdef0123456789abcdef"
XFF = ClientIpConfig(source="x-forwarded-for", trusted_hops=1)
REAL_IP = ClientIpConfig(source="x-real-ip")
CADDY = "172.18.0.5"  # the peer the api sees behind Caddy, a private address


def resolve(
    headers: dict[str, str], config: ClientIpConfig, socket_ip: str | None = None
) -> str:
    return resolve_client_ip(headers, socket_ip, config)


def test_normalize_ip_handles_ports_brackets_zones_and_mapped_v6() -> None:
    assert normalize_ip(" 203.0.113.7 ") == "203.0.113.7"
    assert normalize_ip("203.0.113.7:443") == "203.0.113.7"
    assert normalize_ip("[2001:db8::1]:443") == "2001:db8::1"
    assert normalize_ip("1:2:3:4:5:6:7:8:9") is None
    assert normalize_ip(":::1") is None
    assert normalize_ip("1:2:3:4:5::6:7:8") is None
    assert normalize_ip("fe80::1%eth0") == "fe80::1"
    assert normalize_ip("::ffff:203.0.113.9") == "203.0.113.9"
    assert normalize_ip('"203.0.113.2"') == "203.0.113.2"
    assert normalize_ip("2001:DB8::ABCD") == "2001:db8::abcd"


def test_normalize_ip_canonicalizes_ipv6_spellings_to_one_form() -> None:
    assert (
        len({normalize_ip(s) for s in ("2001:db8:1:2::3", "2001:db8:1:2:0:0:0:3")}) == 1
    )


def test_normalize_ip_maps_ipv4_mapped_spellings_to_plain_ipv4() -> None:
    for s in ("::ffff:6816:105", "0:0:0:0:0:ffff:104.22.1.5"):
        assert normalize_ip(s) == "104.22.1.5"
    for s in ("::ffff:1.2.3.4", "0:0:0:0:0:ffff:1.2.3.4", "::ffff:102:304"):
        assert normalize_ip(s) == "1.2.3.4"


def test_normalize_ip_embeds_a_dotted_ipv4_tail_in_non_mapped_v6() -> None:
    assert normalize_ip("2001::a:b:c:192.0.2.1") == "2001::a:b:c:c000:201"


def test_normalize_ip_rejects_garbage_and_obscured_values() -> None:
    for value in ("", "unknown", "anonymous", "not-an-ip", None):
        assert normalize_ip(value) is None


def test_x_forwarded_for_picks_the_trusted_right_most_hop() -> None:
    assert resolve({"x-forwarded-for": "1.1.1.1, 2.2.2.2"}, XFF) == "2.2.2.2"
    two = ClientIpConfig(source="x-forwarded-for", trusted_hops=2)
    assert resolve({"x-forwarded-for": "forged, 2.2.2.2, 3.3.3.3"}, two) == "2.2.2.2"
    three = ClientIpConfig(source="x-forwarded-for", trusted_hops=3)
    assert resolve({"x-forwarded-for": "1.1.1.1, 2.2.2.2, 3.3.3.3"}, three) == (
        "1.1.1.1"
    )


def test_x_forwarded_for_with_too_few_hops_falls_back_to_the_socket() -> None:
    two = ClientIpConfig(source="x-forwarded-for", trusted_hops=2)
    assert resolve({"x-forwarded-for": "1.2.3.4"}, two, "10.0.0.1") == "10.0.0.1"
    assert resolve({"x-forwarded-for": "1.2.3.4"}, two, None) == "unknown"


def test_x_forwarded_for_skips_empty_comma_entries() -> None:
    assert resolve({"x-forwarded-for": ", ,1.2.3.4"}, XFF) == "1.2.3.4"
    assert resolve({"x-forwarded-for": "1.2.3.4,,"}, XFF) == "1.2.3.4"


def test_the_socket_source_ignores_a_forged_x_real_ip() -> None:
    headers = {"x-real-ip": "9.9.9.9", "x-forwarded-for": "8.8.8.8"}
    assert resolve(headers, ClientIpConfig(), "203.0.113.1") == "203.0.113.1"


def test_a_forged_left_xff_entry_does_not_change_the_key_when_hops_is_1() -> None:
    assert resolve({"x-forwarded-for": "forged, 5.6.7.8"}, XFF) == "5.6.7.8"
    assert resolve({"x-forwarded-for": "other-forged, 5.6.7.8"}, XFF) == "5.6.7.8"


def test_a_cloudflare_peer_with_the_origin_secret_names_cf_connecting_ip() -> None:
    config = ClientIpConfig(source="x-real-ip", cloudflare_origin_secret=SECRET)
    base = {"x-real-ip": "104.22.1.5", "cf-connecting-ip": "47.40.248.203"}
    with_secret = {**base, "x-foodable-origin-secret": SECRET}
    assert resolve(with_secret, config) == "47.40.248.203"
    assert resolve(base, config) == "104.22.1.5"
    wrong = {**base, "x-foodable-origin-secret": "wrong-secret-but-still-32-chars-xx"}
    assert resolve(wrong, config) == "104.22.1.5"
    assert resolve({**base, "x-foodable-origin-secret": "short"}, config) == (
        "104.22.1.5"
    )


def test_a_forged_cf_connecting_ip_is_ignored_when_the_peer_is_not_cloudflare() -> None:
    config = ClientIpConfig(source="x-real-ip", cloudflare_origin_secret=SECRET)
    headers = {
        "x-real-ip": "203.0.113.50",
        "cf-connecting-ip": "1.2.3.4",
        "x-foodable-origin-secret": SECRET,
    }
    assert resolve(headers, config) == "203.0.113.50"


def test_an_invalid_cf_connecting_ip_keeps_the_base_address() -> None:
    config = ClientIpConfig(source="x-real-ip", cloudflare_origin_secret=SECRET)
    headers = {
        "x-real-ip": "104.22.1.5",
        "cf-connecting-ip": "not-ip",
        "x-foodable-origin-secret": SECRET,
    }
    assert resolve(headers, config) == "104.22.1.5"


def test_parse_config_defaults_to_the_socket_with_one_hop() -> None:
    assert parse_client_ip_config(None, None, None) == ClientIpConfig()


@pytest.mark.parametrize(
    ("source", "hops", "secret"),
    [
        ("nope", None, None),
        (None, "0", None),
        (None, "01", None),
        (None, "0x10", None),
        (None, "11", None),
        (None, None, "too-short"),
    ],
)
def test_parse_config_refuses_bad_values(
    source: str | None, hops: str | None, secret: str | None
) -> None:
    with pytest.raises(ClientIpConfigError):
        parse_client_ip_config(source, hops, secret)


def test_parse_config_reads_each_variable() -> None:
    assert parse_client_ip_config("X-Real-IP", "3", SECRET) == ClientIpConfig(
        source="x-real-ip", trusted_hops=3, cloudflare_origin_secret=SECRET
    )


def test_cloudflare_range_edges_and_mapped_spellings() -> None:
    assert is_cloudflare_ip("173.245.48.0")
    assert is_cloudflare_ip("173.245.63.255")
    assert not is_cloudflare_ip("173.245.47.255")
    assert not is_cloudflare_ip("173.245.64.0")
    assert is_cloudflare_ip("2400:cb00::")
    assert is_cloudflare_ip("2400:cb00:ffff:ffff:ffff:ffff:ffff:ffff")
    assert not is_cloudflare_ip("2400:cb01::")
    assert is_cloudflare_ip("::ffff:6816:105")
    assert is_cloudflare_ip("0:0:0:0:0:ffff:104.22.1.5")


def test_rate_limit_key_is_the_v4_address_or_the_v6_64() -> None:
    assert rate_limit_key_for_ip("203.0.113.9") == "203.0.113.9"
    assert rate_limit_key_for_ip("unknown") == "unknown"
    a = rate_limit_key_for_ip("2001:db8:1:2::1")
    assert a == "2001:db8:1:2::/64"
    assert rate_limit_key_for_ip("2001:db8:1:2:0:0:0:3") == a
    assert rate_limit_key_for_ip("2001:db8:1:3::1") == "2001:db8:1:3::/64"


# --- behind Caddy, and the web's forwarded visitor address (Risks, Q58, Q67)


def test_behind_caddy_x_real_ip_names_each_visitor_not_caddy() -> None:
    first = resolve({"x-real-ip": "203.0.113.7"}, REAL_IP, CADDY)
    second = resolve({"x-real-ip": "198.51.100.4"}, REAL_IP, CADDY)
    assert (first, second) == ("203.0.113.7", "198.51.100.4")


def test_behind_caddy_the_socket_source_puts_every_visitor_in_one_bucket() -> None:
    # Why CLIENT_IP_SOURCE must be x-real-ip there: on the socket default every
    # request comes from Caddy.
    first = resolve({"x-real-ip": "203.0.113.7"}, ClientIpConfig(), CADDY)
    second = resolve({"x-real-ip": "198.51.100.4"}, ClientIpConfig(), CADDY)
    assert first == second == CADDY


def test_the_webs_forwarded_address_counts_from_a_private_peer() -> None:
    headers = {"x-foodable-client-ip": "203.0.113.7"}
    assert resolve(headers, REAL_IP, "10.0.0.8") == "203.0.113.7"
    assert resolve(headers, REAL_IP, "127.0.0.1") == "203.0.113.7"
    assert resolve(headers, REAL_IP, "fd12::8") == "203.0.113.7"


def test_the_webs_forwarded_address_is_ignored_from_a_public_peer() -> None:
    headers = {"x-foodable-client-ip": "1.2.3.4"}
    assert resolve(headers, ClientIpConfig(), "203.0.113.99") == "203.0.113.99"


def test_a_malformed_forwarded_address_falls_back_to_the_usual_rules() -> None:
    headers = {"x-foodable-client-ip": "not-an-ip", "x-real-ip": "203.0.113.7"}
    assert resolve(headers, REAL_IP, CADDY) == "203.0.113.7"


def test_the_webs_forwarded_address_counts_only_from_trusted_proxy_cidrs() -> None:
    # Q58: a configurable trusted-peer list, so an api reached through an edge whose
    # source address is private can stop trusting that edge.
    base = {"DATABASE_URL": "postgresql://x/y", "SESSION_SECRET": "s" * 32}
    headers = {"x-foodable-client-ip": "203.0.113.7", "x-real-ip": "198.51.100.1"}
    narrow = Settings.from_env(
        {
            **base,
            "CLIENT_IP_SOURCE": "x-real-ip",
            "TRUSTED_PROXY_CIDRS": " 10.1.0.0/16 , fd12::/16 ",
        }
    ).client_ip_config()
    assert resolve(headers, narrow, "10.1.4.2") == "203.0.113.7"
    assert resolve(headers, narrow, "fd12::8") == "203.0.113.7"
    # private, but outside the list: the usual rules apply
    assert resolve(headers, narrow, "10.2.0.5") == "198.51.100.1"
    assert resolve(headers, narrow, "127.0.0.1") == "198.51.100.1"
    nobody = Settings.from_env({**base, "TRUSTED_PROXY_CIDRS": "none"})
    assert resolve(headers, nobody.client_ip_config(), "10.1.4.2") == "10.1.4.2"
    # unset: the private ranges, as before
    default = Settings.from_env(base).client_ip_config()
    assert resolve(headers, default, "192.168.1.4") == "203.0.113.7"
    for bad in ("10.0.0.0/33", "10.0.0.1/8", "not-a-cidr", "10.0.0.0/8,,x"):
        with pytest.raises(ConfigError, match="TRUSTED_PROXY_CIDRS") as caught:
            Settings.from_env({**base, "TRUSTED_PROXY_CIDRS": bad})
        assert bad not in str(caught.value)
