"""The api's environment, read once at boot.

Rules carried over from the Bun app: ``DATABASE_URL`` is required, a blank
``DATABASE_APP_URL`` means unset (and with ``APP_ENV=production`` stops the boot:
there every request would run as the table owner, with row level security off),
and the signing secret is ``SESSION_SECRET``
or else ``OAUTH_CLIENT_SECRET``, both unstripped, exactly as the Bun app read
them. Whichever signs must be 32+ characters, and with ``APP_ENV=production``
``SESSION_SECRET`` must be set: no fallback to the OAuth client secret. A bad value stops the boot with a ``ConfigError`` that
names the variable and never prints its value.

The client-IP variables (``core/client_ip.py``):

- ``CLIENT_IP_SOURCE``: ``socket`` (default), ``x-real-ip`` (behind Caddy) or
  ``x-forwarded-for``. With ``APP_ENV=production`` it must be set: unset there, the
  boot stops, since behind Caddy every visitor would share Caddy's address;
- ``TRUSTED_PROXY_HOPS``: which ``X-Forwarded-For`` hop is the visitor (default 1);
- ``CLOUDFLARE_ORIGIN_SECRET``: 32+ characters, set when Cloudflare fronts the deploy;
- ``TRUSTED_PROXY_CIDRS``: comma-separated CIDR ranges of the peers (the web, Caddy)
  whose ``X-Foodable-Client-IP`` names the visitor, or ``none``. Unset, the private
  ranges: 10/8, 172.16/12, 192.168/16, 100.64/10, 127/8, fc00::/7 and ::1.

``FOODABLE_JOBS``: ``on`` (default) or ``off``. Off, the process serves requests and
runs no background job: for a deploy that runs beside another server still running
its own (a cutover's first stage).

``OFF_REGION``: ``us`` (default), ``europe`` or ``all``. Anything else stops the boot.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, Self

from foodable_api.core.client_ip import (
    ClientIpConfig,
    ClientIpConfigError,
    parse_client_ip_config,
)
from foodable_api.core.js_text import js_trim

MIN_SESSION_SECRET_LEN = 32
AppEnv = Literal["production", "local", "test"]
APP_ENVS: dict[str, AppEnv] = {
    "production": "production",
    "local": "local",
    "test": "test",
}
Region = Literal["us", "europe", "all"]
_REGIONS: dict[str, Region] = {"us": "us", "europe": "europe", "all": "all"}


class ConfigError(Exception):
    """The environment is not usable; the message names the variable."""


def _text(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name)
    if value is None:
        return None
    value = js_trim(value)
    return value or None


def _raw(env: Mapping[str, str], name: str) -> str | None:
    """The value exactly as set; only an empty one is unset (JavaScript's ``if (value)``)."""
    return env.get(name) or None


def _list(env: Mapping[str, str], name: str) -> tuple[str, ...]:
    raw = env.get(name) or ""
    return tuple(js_trim(part) for part in raw.split(",") if js_trim(part))


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str = field(repr=False)
    database_app_url: str | None = field(repr=False)
    session_secret: str = field(repr=False)
    port: int
    app_env: AppEnv
    public_origin: str | None
    allowed_origins: tuple[str, ...]
    # Read once here, used by the modules that own them (auth, OAuth, client IP, signup, OFF).
    oauth_client_id: str | None
    oauth_client_secret: str | None = field(repr=False)
    allowed_redirect_uris: str | None
    client_ip_source: str | None
    trusted_proxy_hops: str | None
    cloudflare_origin_secret: str | None = field(repr=False)
    trusted_proxy_cidrs: str | None
    off_user_agent: str | None
    off_region: Region
    signup_policy: str | None
    # The local flag overlay (core/flags.py).
    foodable_flags: str | None = None
    # FOODABLE_JOBS: whether the lifespan starts the background jobs.
    jobs_enabled: bool = True

    def client_ip_config(self) -> ClientIpConfig:
        """How rate limits and bans find the visitor's address (validated at boot)."""
        return parse_client_ip_config(
            self.client_ip_source,
            self.trusted_proxy_hops,
            self.cloudflare_origin_secret,
            self.trusted_proxy_cidrs,
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Self:
        env = os.environ if env is None else env
        database_url = _text(env, "DATABASE_URL")
        if database_url is None:
            raise ConfigError("Missing DATABASE_URL")
        # Both secrets are read raw, never stripped: a stripped copy would sign
        # with a different HMAC key, and every session and token already signed
        # would stop verifying.
        oauth_client_secret = _raw(env, "OAUTH_CLIENT_SECRET")
        app_env = _app_env(env)
        settings = cls(
            database_url=database_url,
            database_app_url=_text(env, "DATABASE_APP_URL"),
            session_secret=_session_secret(env, oauth_client_secret, app_env),
            port=_port(env),
            app_env=app_env,
            public_origin=_text(env, "PUBLIC_ORIGIN"),
            allowed_origins=_list(env, "ALLOWED_ORIGINS"),
            oauth_client_id=_text(env, "OAUTH_CLIENT_ID"),
            oauth_client_secret=oauth_client_secret,
            allowed_redirect_uris=_text(env, "ALLOWED_REDIRECT_URIS"),
            client_ip_source=_text(env, "CLIENT_IP_SOURCE"),
            trusted_proxy_hops=_text(env, "TRUSTED_PROXY_HOPS"),
            cloudflare_origin_secret=_text(env, "CLOUDFLARE_ORIGIN_SECRET"),
            trusted_proxy_cidrs=_text(env, "TRUSTED_PROXY_CIDRS"),
            off_user_agent=_text(env, "OFF_USER_AGENT"),
            off_region=_off_region(env),
            signup_policy=_text(env, "FOODABLE_SIGNUP_POLICY"),
            foodable_flags=_text(env, "FOODABLE_FLAGS"),
            jobs_enabled=_jobs_enabled(env),
        )
        if settings.app_env == "production" and settings.database_app_url is None:
            raise ConfigError(
                "DATABASE_APP_URL must be set when APP_ENV=production: the database "
                "as the foodable_app role, so row level security applies"
            )
        if settings.app_env == "production" and settings.client_ip_source is None:
            raise ConfigError(
                "CLIENT_IP_SOURCE must be set when APP_ENV=production: x-real-ip "
                "behind Caddy, socket when the api faces visitors directly"
            )
        try:
            settings.client_ip_config()
        except ClientIpConfigError as error:
            raise ConfigError(str(error)) from error
        return settings


def _session_secret(
    env: Mapping[str, str], oauth_client_secret: str | None, app_env: AppEnv
) -> str:
    session = _raw(env, "SESSION_SECRET")
    if session:
        if len(session) < MIN_SESSION_SECRET_LEN:
            raise ConfigError(
                f"SESSION_SECRET must be at least {MIN_SESSION_SECRET_LEN} characters"
            )
        return session
    if app_env == "production":
        raise ConfigError("SESSION_SECRET must be set when APP_ENV=production")
    if oauth_client_secret is None:
        raise ConfigError(
            "SESSION_SECRET is unset and so is its fallback OAUTH_CLIENT_SECRET"
        )
    if len(oauth_client_secret) < MIN_SESSION_SECRET_LEN:
        raise ConfigError(
            "SESSION_SECRET is unset and its fallback OAUTH_CLIENT_SECRET is shorter "
            f"than {MIN_SESSION_SECRET_LEN} characters"
        )
    return oauth_client_secret


def _port(env: Mapping[str, str]) -> int:
    raw = _text(env, "PORT")
    if raw is None:
        return 8080
    # ASCII digits only: ``str.isdigit()`` is also true for "²" and for other scripts'
    # digits, which ``int()`` either rejects with a bare ValueError or reads as a number.
    if not (raw.isascii() and raw.isdigit()) or not 1 <= int(raw) <= 65535:
        raise ConfigError("PORT must be an integer from 1 to 65535")
    return int(raw)


def _jobs_enabled(env: Mapping[str, str]) -> bool:
    raw = _text(env, "FOODABLE_JOBS")
    if raw is None or raw == "on":
        return True
    if raw == "off":
        return False
    raise ConfigError("FOODABLE_JOBS must be on or off")


def _off_region(env: Mapping[str, str]) -> Region:
    raw = _text(env, "OFF_REGION")
    if raw is None:
        return "us"
    region = _REGIONS.get(raw)
    if region is None:
        raise ConfigError("OFF_REGION must be us, europe or all")
    return region


def _app_env(env: Mapping[str, str]) -> AppEnv:
    raw = _text(env, "APP_ENV")
    if raw is None:
        return "local"
    app_env = APP_ENVS.get(raw)
    if app_env is None:
        raise ConfigError(f"APP_ENV must be one of {', '.join(APP_ENVS)}")
    return app_env
