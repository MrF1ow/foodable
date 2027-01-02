"""core/config.py: the api's environment and its fail-fast rules."""

import pytest

from foodable_api.core.client_ip import ClientIpConfig
from foodable_api.core.config import ConfigError, Settings

DB = "postgres://owner@db/foodable"
APP_DB = "postgres://foodable_app@db/foodable"
SECRET = "s" * 32


def env(**extra: str) -> dict[str, str]:
    return {"DATABASE_URL": DB, "SESSION_SECRET": SECRET, **extra}


def test_the_minimum_environment_boots_with_the_documented_defaults() -> None:
    s = Settings.from_env(env())
    assert s.database_url == DB
    assert s.database_app_url is None
    assert s.session_secret == SECRET
    assert s.port == 8080
    assert s.app_env == "local"
    assert s.allowed_origins == ()
    assert s.public_origin is None


def test_database_url_is_required() -> None:
    with pytest.raises(ConfigError, match="DATABASE_URL"):
        Settings.from_env({"SESSION_SECRET": SECRET})
    with pytest.raises(ConfigError, match="DATABASE_URL"):
        Settings.from_env(env(DATABASE_URL="   "))


def test_the_app_url_is_trimmed_and_blank_means_unset() -> None:
    assert Settings.from_env(env(DATABASE_APP_URL="  ")).database_app_url is None
    app = "postgres://foodable_app@db/foodable"
    assert Settings.from_env(env(DATABASE_APP_URL=f" {app} ")).database_app_url == app


def test_session_secret_must_be_32_characters_or_boot_fails() -> None:
    with pytest.raises(ConfigError, match="at least 32"):
        Settings.from_env(env(SESSION_SECRET="short"))


def test_session_secret_falls_back_to_a_long_enough_oauth_client_secret() -> None:
    fallback = "o" * 32
    s = Settings.from_env({"DATABASE_URL": DB, "OAUTH_CLIENT_SECRET": fallback})
    assert s.session_secret == fallback


def test_a_short_oauth_client_secret_is_no_fallback() -> None:
    with pytest.raises(ConfigError, match="shorter than 32") as caught:
        Settings.from_env({"DATABASE_URL": DB, "OAUTH_CLIENT_SECRET": "short-secret"})
    assert "short-secret" not in str(caught.value)


def test_production_requires_session_secret_and_never_falls_back() -> None:
    base = {
        "DATABASE_URL": DB,
        "APP_ENV": "production",
        "CLIENT_IP_SOURCE": "socket",
        "DATABASE_APP_URL": APP_DB,
    }
    for fallback in ("short-secret", "o" * 32):
        with pytest.raises(ConfigError, match="SESSION_SECRET must be set") as caught:
            Settings.from_env({**base, "OAUTH_CLIENT_SECRET": fallback})
        assert fallback not in str(caught.value)
    s = Settings.from_env(
        {**base, "SESSION_SECRET": SECRET, "OAUTH_CLIENT_SECRET": "x"}
    )
    assert s.session_secret == SECRET


def test_the_two_secrets_are_read_raw_so_the_hmac_key_matches_the_typescript_server() -> (
    None
):
    # The Bun app used process.env.* as it was: a trailing newline or space from a
    # pasted platform variable is part of the key, so what it signed still verifies.
    raw = "s" * 31 + "\n"
    fallback = Settings.from_env({"DATABASE_URL": DB, "OAUTH_CLIENT_SECRET": raw})
    assert fallback.session_secret == raw
    assert fallback.oauth_client_secret == raw
    padded = "k" * 31 + " "
    assert Settings.from_env(env(SESSION_SECRET=padded)).session_secret == padded
    # A blank-looking fallback is still a value there (only "" is unset).
    blank = Settings.from_env({"DATABASE_URL": DB, "OAUTH_CLIENT_SECRET": " " * 32})
    assert blank.session_secret == " " * 32


def test_the_length_check_counts_the_raw_session_secret() -> None:
    # 31 characters and a newline is 32 raw characters: long enough, as in TS.
    assert Settings.from_env(env(SESSION_SECRET="k" * 31 + "\n")).session_secret
    # 31 raw characters stay too short whatever surrounds them.
    with pytest.raises(ConfigError, match="at least 32"):
        Settings.from_env(env(SESSION_SECRET="k" * 31))
    # An empty value is unset, so the fallback applies.
    fallback = "f" * 32
    s = Settings.from_env(env(SESSION_SECRET="", OAUTH_CLIENT_SECRET=fallback))
    assert s.session_secret == fallback


def test_session_secret_is_required_when_there_is_no_fallback() -> None:
    with pytest.raises(ConfigError, match="OAUTH_CLIENT_SECRET"):
        Settings.from_env({"DATABASE_URL": DB})


def test_port_is_an_integer_in_range() -> None:
    assert Settings.from_env(env(PORT="9123")).port == 9123
    for bad in ("abc", "0", "70000", "-1", "80.5"):
        with pytest.raises(ConfigError, match="PORT"):
            Settings.from_env(env(PORT=bad))


def test_port_takes_ascii_digits_only() -> None:
    # str.isdigit() is true for superscript two (int() then raises a bare ValueError)
    # and for Arabic-Indic and full-width digits (int() reads them as 3 and 123): none
    # is a port, and the refusal names the variable.
    for bad in ("\u00b2", "\u0663", "\uff11\uff12\uff13", "8080\u00b2", " \u0663"):
        with pytest.raises(ConfigError, match="PORT"):
            Settings.from_env(env(PORT=bad))


def test_app_env_is_one_of_three_values() -> None:
    for value in ("production", "local", "test"):
        settings = Settings.from_env(
            env(APP_ENV=value, CLIENT_IP_SOURCE="socket", DATABASE_APP_URL=APP_DB)
        )
        assert settings.app_env == value
    with pytest.raises(ConfigError, match="APP_ENV"):
        Settings.from_env(env(APP_ENV="staging"))


def test_production_refuses_to_boot_without_an_explicit_client_ip_source() -> None:
    # Unset, every visitor behind Caddy would share Caddy's address, and one person's
    # failed sign-ins would lock the whole household out. Production must say.
    prod = {"APP_ENV": "production", "DATABASE_APP_URL": APP_DB}
    with pytest.raises(ConfigError, match="CLIENT_IP_SOURCE") as refused:
        Settings.from_env(env(**prod))
    assert "APP_ENV=production" in str(refused.value)
    with pytest.raises(ConfigError, match="CLIENT_IP_SOURCE"):
        Settings.from_env(env(**prod, CLIENT_IP_SOURCE="  "))
    for source in ("x-real-ip", "socket", "x-forwarded-for"):
        s = Settings.from_env(env(**prod, CLIENT_IP_SOURCE=source))
        assert s.client_ip_source == source
    # Off production the socket default stands, as before.
    assert Settings.from_env(env()).client_ip_source is None
    assert Settings.from_env(env(APP_ENV="test")).client_ip_source is None


def test_production_refuses_to_boot_without_the_app_role_url() -> None:
    # Unset, every request runs as the table owner and row level security is off.
    prod = {"APP_ENV": "production", "CLIENT_IP_SOURCE": "x-real-ip"}
    with pytest.raises(ConfigError, match="DATABASE_APP_URL") as refused:
        Settings.from_env(env(**prod))
    assert "APP_ENV=production" in str(refused.value)
    assert DB not in str(refused.value)
    with pytest.raises(ConfigError, match="DATABASE_APP_URL"):
        Settings.from_env(env(**prod, DATABASE_APP_URL="  "))
    s = Settings.from_env(env(**prod, DATABASE_APP_URL=APP_DB))
    assert s.database_app_url == APP_DB
    # Off production it stays optional.
    assert Settings.from_env(env()).database_app_url is None
    assert Settings.from_env(env(APP_ENV="test")).database_app_url is None


def test_off_region_defaults_to_us_and_refuses_anything_else() -> None:
    assert Settings.from_env(env()).off_region == "us"
    assert Settings.from_env(env(OFF_REGION="  ")).off_region == "us"
    assert Settings.from_env(env(OFF_REGION=" europe ")).off_region == "europe"
    for value in ("us", "europe", "all"):
        assert Settings.from_env(env(OFF_REGION=value)).off_region == value
    with pytest.raises(ConfigError, match="OFF_REGION must be us, europe or all"):
        Settings.from_env(env(OFF_REGION="US"))


def test_the_background_jobs_run_unless_foodable_jobs_is_off() -> None:
    assert Settings.from_env(env()).jobs_enabled is True
    assert Settings.from_env(env(FOODABLE_JOBS="on")).jobs_enabled is True
    assert Settings.from_env(env(FOODABLE_JOBS=" off ")).jobs_enabled is False
    with pytest.raises(ConfigError, match="FOODABLE_JOBS"):
        Settings.from_env(env(FOODABLE_JOBS="no"))


def test_allowed_origins_is_a_trimmed_comma_list() -> None:
    s = Settings.from_env(
        env(ALLOWED_ORIGINS=" https://a.example , https://b.example ,, ")
    )
    assert s.allowed_origins == ("https://a.example", "https://b.example")


def test_the_pass_through_variables_are_kept_for_the_phases_that_use_them() -> None:
    s = Settings.from_env(
        env(
            PUBLIC_ORIGIN="https://food.example",
            OAUTH_CLIENT_ID="id",
            OAUTH_CLIENT_SECRET="secret",
            ALLOWED_REDIRECT_URIS="https://x/cb",
            CLIENT_IP_SOURCE="x-real-ip",
            TRUSTED_PROXY_HOPS="1",
            CLOUDFLARE_ORIGIN_SECRET="c" * 32,
            OFF_USER_AGENT="Foodable (ops@example.invalid)",
            FOODABLE_SIGNUP_POLICY="closed",
        )
    )
    assert s.public_origin == "https://food.example"
    assert s.oauth_client_id == "id"
    assert s.oauth_client_secret == "secret"
    assert s.client_ip_source == "x-real-ip"
    assert s.trusted_proxy_hops == "1"
    assert s.signup_policy == "closed"


def test_the_repr_never_prints_a_secret_or_a_password() -> None:
    s = Settings.from_env(
        env(
            DATABASE_URL="postgres://owner:hunter2@db/foodable",
            OAUTH_CLIENT_SECRET="oauth-secret-value",
        )
    )
    text = repr(s)
    for secret in ("hunter2", SECRET, "oauth-secret-value"):
        assert secret not in text


def test_a_bad_client_ip_setting_stops_the_boot_without_printing_a_secret() -> None:
    base = {"DATABASE_URL": "postgresql://x/y", "SESSION_SECRET": "s" * 32}
    with pytest.raises(ConfigError, match="CLIENT_IP_SOURCE"):
        Settings.from_env({**base, "CLIENT_IP_SOURCE": "cookie"})
    with pytest.raises(ConfigError, match="CLOUDFLARE_ORIGIN_SECRET") as caught:
        Settings.from_env({**base, "CLOUDFLARE_ORIGIN_SECRET": "short-secret"})
    assert "short-secret" not in str(caught.value)
    behind_caddy = Settings.from_env({**base, "CLIENT_IP_SOURCE": "x-real-ip"})
    assert behind_caddy.client_ip_config() == ClientIpConfig(source="x-real-ip")
