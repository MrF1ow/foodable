"""The OAuth 2.1 authorization server's rules and storage.

Ports of ``apps/server/src/oauth-redirect.ts`` (the redirect allowlist and the PKCE
challenge shape) and the token half of ``src/db/tokens.ts`` over the same tables
(``registered_clients``, ``auth_codes``, ``oauth_tokens``, ``refresh_tokens``), so an
agent connected through the Bun server keeps working against the api and the other
way round. Tokens are opaque uuids handed to the agent once; the tables keep only
their sha256 hex (``token_hash``), so a copy of a row signs nobody in. An access token
lives an hour and a refresh token 30 days, rotated on every refresh (which also ends
the access token issued beside it); codes live ten minutes.

Every mint or revoke of one member's tokens holds ``oauth-tokens:<user id>`` (the
same key as the Bun server), so a refresh racing a Disconnect never leaves a live
pair behind.

FastMCP's own ``OAuthProvider`` is not used: its routes sit under ``/mcp``, it issues
client secrets at ``/register`` and drops ``none``; these rules answer exactly
as today instead, and ``core/auth/routes.py`` serves them at the root.
"""

import base64
import hashlib
import logging
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import parse_qsl

from psycopg import sql

from foodable_api.core import clock, ids, js_date, whatwg_url
from foodable_api.core.actor import SystemActor
from foodable_api.core.db import Tx, advisory_xact_lock, run
from foodable_api.core.js_text import js_trim, to_usv

logger = logging.getLogger("foodable.auth")

ACCESS_TOKEN_TTL = timedelta(hours=1)
TOKEN_EXPIRES_IN_SECONDS = int(ACCESS_TOKEN_TTL.total_seconds())
REFRESH_TOKEN_TTL = timedelta(days=30)
CODE_TTL = timedelta(minutes=10)
GRANT_VALUE_MAX = 512

CLAUDE_EXACT = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)
CHATGPT_LEGACY_EXACT = "https://chatgpt.com/connector_platform_oauth_redirect"
CHATGPT_OAUTH_PREFIX = "/connector/oauth/"
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})

# Matched whole (``fullmatch``): Python's "$" also matches before a final newline,
# JS's does not.
_PKCE_CHALLENGE = re.compile(r"[A-Za-z0-9\-._~]{43,128}")
_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE | re.ASCII,
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# oauth_tokens.client_id is text (it may hold the deploy-wide id) and
# registered_clients.id a uuid: the token side is cast, and only when uuid-shaped, so
# the lookup is a primary-key probe and a non-uuid id is "no registration".
_BEARER_LOOKUP_SQL = (
    "select t.user_id, t.client_id, "
    "(select rc.client_name from public.registered_clients rc where rc.id = "
    "case when t.client_id ~* "
    "'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' "
    "then t.client_id::uuid end) as client_name, t.last_used_at "
    "from public.oauth_tokens t where t.token = %s and t.expires_at > now()"
)


def token_hash(token: str) -> str:
    """What ``oauth_tokens.token`` and ``refresh_tokens.token`` store for a token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def extra_redirect_uris(raw: str | None) -> tuple[str, ...]:
    """``ALLOWED_REDIRECT_URIS``: more exact callbacks, comma separated."""
    return tuple(js_trim(part) for part in (raw or "").split(",") if js_trim(part))


# No real callback comes near this; refusing first keeps a 1 MiB body from holding the
# event loop in the pure-Python parse.
REDIRECT_URI_MAX = 4096
# ``/register`` needs no account, so what one registration may store is capped; a
# real client lists one or two short callbacks.
REGISTER_REDIRECT_URIS_MAX = 10
REGISTER_REDIRECT_URI_MAX = 2048
# A registration that issued no code or token within this long is dropped.
UNUSED_CLIENT_TTL = timedelta(days=1)


def _custom_scheme_text(raw: str) -> str | None:
    """An app callback with its own scheme (``cursor://…``, ``vscode://…``) spelled as
    ``new URL`` spells it, or None. Such a URI is only ever allowed as an exact
    ``ALLOWED_REDIRECT_URIS`` entry, so only plain printable ASCII without a query or
    fragment is taken; anything else is refused, never guessed at."""
    text = to_usv(raw).strip(whatwg_url.C0_OR_SPACE)
    text = text.replace("\t", "").replace("\n", "").replace("\r", "")
    scheme, colon, rest = text.partition(":")
    if (
        not colon
        or not scheme
        or not ("a" <= scheme[0].lower() <= "z")
        or any(not (c.isascii() and (c.isalnum() or c in "+-.")) for c in scheme)
        or scheme.lower() in whatwg_url.SPECIAL_PORTS
        or not rest
        or any(not ("!" <= c <= "~") or c in "?#\\%" for c in rest)
    ):
        return None
    return f"{scheme.lower()}:{rest}"


def is_allowed_redirect_uri(raw: str, extra: tuple[str, ...] = ()) -> bool:
    """Claude's and ChatGPT's callbacks, http loopback, or an exact extra entry.

    Judged on the URL as ``new URL`` parses it (``whatwg_url.parse``), the same parse
    ``callback_location`` sends the code to, so ``\\`` and dot segments cannot
    resolve a ChatGPT callback out of ``/connector/oauth/`` after it is checked.
    """
    if len(raw) > REDIRECT_URI_MAX:
        return False
    url = whatwg_url.parse(raw)
    if url is None:
        custom = _custom_scheme_text(raw)
        return custom is not None and any(
            _custom_scheme_text(e) == custom for e in extra
        )
    if url.username or url.password or url.hash:
        return False
    if url.scheme == "http" and url.host in LOOPBACK_HOSTS:
        return True
    if url.search:
        return False
    href = url.href
    builtins = (*CLAUDE_EXACT, CHATGPT_LEGACY_EXACT)
    if any(_href(b) == href for b in builtins):
        return True
    if (
        url.scheme == "https"
        and url.host == "chatgpt.com"
        and url.port is None
        and url.pathname.startswith(CHATGPT_OAUTH_PREFIX)
    ):
        segment = url.pathname[len(CHATGPT_OAUTH_PREFIX) :]
        if segment and "/" not in segment:
            return True
    return any(_href(e) == href for e in extra)


def _href(raw: str) -> str | None:
    url = whatwg_url.parse(raw)
    return None if url is None else url.href


def is_valid_pkce_challenge(challenge: str) -> bool:
    return bool(_PKCE_CHALLENGE.fullmatch(challenge))


# --- the callback a successful authorization redirects to


def _form_encode(text: str) -> str:
    """The ``application/x-www-form-urlencoded`` serializer (``URLSearchParams``)."""
    return "".join(
        "+"
        if char == " "
        else char
        if char.isascii() and (char.isalnum() or char in "*-._")
        else "".join(f"%{byte:02X}" for byte in char.encode("utf-8"))
        for char in to_usv(text)
    )


def _set_params(
    query: list[tuple[str, str]], values: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    """``URLSearchParams.set`` for each of ``values``: the first parameter of that name
    takes the value where it stands and later ones go; a missing one is appended."""
    for name, value in values:
        first = next((i for i, (key, _) in enumerate(query) if key == name), None)
        if first is None:
            query.append((name, value))
            continue
        query = [
            (key, value if i == first else old)
            for i, (key, old) in enumerate(query)
            if key != name or i == first
        ]
    return query


def callback_location(redirect_uri: str, code: str, state: str) -> str:
    """The agent's callback with ``code`` and ``state`` set, spelled as TS's
    ``new URL(redirectUri)`` plus ``searchParams.set`` spells it: always ASCII, so it
    fits a ``Location`` header whatever the registered callback holds.

    Built from the very parse ``is_allowed_redirect_uri`` judged.
    """
    url = whatwg_url.parse(redirect_uri)
    if url is None:
        custom = _custom_scheme_text(redirect_uri)
        if custom is None:
            raise ValueError("not an allowed redirect uri")
        params = [("code", code), ("state", state)]
        return (
            custom
            + "?"
            + "&".join(f"{_form_encode(k)}={_form_encode(v)}" for k, v in params)
        )
    query = _set_params(
        parse_qsl(url.query or "", keep_blank_values=True),
        [("code", code), ("state", state)],
    )
    return url.serialize(
        "&".join(f"{_form_encode(k)}={_form_encode(v)}" for k, v in query)
    )


def pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def is_grant_value(value: object) -> bool:
    """A token-endpoint credential worth looking up: short printable text."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= GRANT_VALUE_MAX
        and not _CONTROL.search(value)
    )


def _now() -> datetime:
    return clock.now()


# --- registered clients


async def register_client(
    client_name: str | None, redirect_uris: list[str]
) -> str | None:
    """Store a dynamic registration and return its id; ``None`` when it could not
    be written (the caller answers with the deploy-wide id instead).

    A lone surrogate is stored as U+FFFD, as Bun.sql writes it, so only what TS
    cannot store either (a NUL, a name over 255 characters, a database down) falls
    back."""
    try:
        async with run(SystemActor()) as tx:
            row = await tx.one(
                "insert into public.registered_clients (client_name, redirect_uris) "
                "values (%s, %s::text[]) returning id",
                (
                    None if client_name is None else to_usv(client_name),
                    [to_usv(uri) for uri in redirect_uris],
                ),
                "register client",
            )
    except Exception:
        return None
    return str(row["id"])


def is_storable_client_metadata(redirect_uris: list[object]) -> bool:
    """Whether ``/register`` may store this many redirect URIs of this length."""
    return len(redirect_uris) <= REGISTER_REDIRECT_URIS_MAX and all(
        not isinstance(uri, str) or len(uri) <= REGISTER_REDIRECT_URI_MAX
        for uri in redirect_uris
    )


async def sweep_unused_clients() -> int:
    """Delete registrations older than ``UNUSED_CLIENT_TTL`` that hold no pending
    sign-in, auth code, access token or refresh token (a job)."""
    async with run(SystemActor()) as tx:
        gone = await tx.fetch(
            "delete from public.registered_clients rc where rc.registered_at < %s "
            "and not exists (select 1 from public.oauth_login_sessions ls "
            "where ls.payload->>'clientId' = rc.id::text and ls.expires_at > now()) "
            "and not exists (select 1 from public.auth_codes a "
            "where a.client_id = rc.id::text) "
            "and not exists (select 1 from public.oauth_tokens t "
            "where t.client_id = rc.id::text) "
            "and not exists (select 1 from public.refresh_tokens r "
            "where r.client_id = rc.id::text) "
            "returning 1",
            (_now() - UNUSED_CLIENT_TTL,),
        )
    return len(gone)


async def is_registered_client(client_id: str) -> bool:
    if not _UUID.fullmatch(client_id):
        return False
    try:
        async with run(SystemActor()) as tx:
            found = await tx.maybe_one(
                "select id from public.registered_clients where id = %s",
                (client_id,),
                "check registered client",
            )
    except Exception:
        return False
    return found is not None


async def client_name(client_id: str) -> str | None:
    if not _UUID.fullmatch(client_id):
        return None
    async with run(SystemActor()) as tx:
        found = await tx.maybe_one(
            "select client_name from public.registered_clients where id = %s",
            (client_id,),
            "client name",
        )
    return found["client_name"] if found else None


# --- codes and tokens


async def store_auth_code(
    code: str,
    redirect_uri: str,
    user_id: str,
    code_challenge: str | None,
    client_id: str | None,
) -> None:
    async with run(SystemActor()) as tx:
        await tx.execute(
            "insert into public.auth_codes "
            "(code, redirect_uri, user_id, code_challenge, client_id, expires_at) "
            "values (%s, %s, %s, %s, %s, %s)",
            (code, redirect_uri, user_id, code_challenge, client_id, _now() + CODE_TTL),
        )


async def _store_pair(
    tx: Tx,
    user_id: str,
    client_id: str | None,
    connected_at: datetime | None = None,
    last_used_at: datetime | None = None,
) -> tuple[str, str]:
    """A new pair; a refresh passes when the app first connected (the refresh
    token's ``created_at``) and last used its token, so Settings keeps showing them."""
    access, refresh = ids.new_id(), ids.new_id()
    now = _now()
    await tx.execute(
        "insert into public.oauth_tokens "
        "(token, user_id, expires_at, client_id, last_used_at) "
        "values (%s, %s, %s, %s, %s) on conflict (token) do update set "
        "user_id = excluded.user_id, expires_at = excluded.expires_at, "
        "client_id = excluded.client_id, last_used_at = excluded.last_used_at",
        (token_hash(access), user_id, now + ACCESS_TOKEN_TTL, client_id, last_used_at),
    )
    await tx.execute(
        "insert into public.refresh_tokens "
        "(token, user_id, client_id, expires_at, access_token, created_at) "
        "values (%s, %s, %s, %s, %s, %s)",
        (
            token_hash(refresh),
            user_id,
            client_id,
            now + REFRESH_TOKEN_TTL,
            token_hash(access),
            connected_at or now,
        ),
    )
    return access, refresh


async def lock_member_tokens(tx: Tx, user_id: str) -> None:
    await advisory_xact_lock(tx, f"oauth-tokens:{user_id}")


@dataclass(frozen=True, slots=True)
class TokenPair:
    access_token: str
    refresh_token: str


@dataclass(frozen=True, slots=True)
class Refusal:
    """The OAuth error body the token endpoint answers (400)."""

    body: dict[str, str]


async def _with_locked_owner[T](
    table: str, column: str, value: str, exchange: Callable[[Tx], Awaitable[T]]
) -> T | None:
    # Only whose lock to take: the exchange's own delete checks the expiry, so that
    # rule lives in one place.
    query = sql.SQL("select user_id from {} where {} = %s").format(
        sql.Identifier("public", table), sql.Identifier(column)
    )
    async with run(SystemActor()) as tx:
        owner = await tx.maybe_one(query, (value,), f"find {table} owner")
        if owner is None:
            return None
        await lock_member_tokens(tx, str(owner["user_id"]))
        return await exchange(tx)


async def exchange_code(
    code: str, redirect_uri: str | None, client_id: str | None, verifier: str | None
) -> TokenPair | Refusal:
    """Spend ``code`` and issue a pair, checking redirect, client and PKCE.

    A failed check returns (the code stays spent, as today); nothing is issued.
    """

    async def exchange(tx: Tx) -> TokenPair | Refusal:
        data = await tx.maybe_one(
            "delete from public.auth_codes where code = %s and expires_at > now() "
            "returning redirect_uri, user_id, code_challenge, client_id",
            (code,),
            "consume auth code",
        )
        if data is None:
            return Refusal({"error": "invalid_grant"})
        if not redirect_uri:
            return Refusal({"error": "invalid_request"})
        if redirect_uri != data["redirect_uri"]:
            return Refusal({"error": "invalid_grant"})
        if client_id and data["client_id"] and client_id != data["client_id"]:
            return Refusal({"error": "invalid_grant"})
        if not data["code_challenge"]:
            return Refusal({"error": "invalid_grant"})
        if not verifier:
            return Refusal(
                {
                    "error": "invalid_request",
                    "error_description": "code_verifier required",
                }
            )
        if pkce_s256(verifier) != data["code_challenge"]:
            return Refusal({"error": "invalid_grant"})
        access, refresh = await _store_pair(tx, str(data["user_id"]), data["client_id"])
        return TokenPair(access, refresh)

    result = await _with_locked_owner("auth_codes", "code", code, exchange)
    return result if result is not None else Refusal({"error": "invalid_grant"})


async def exchange_refresh(
    refresh_token: str, client_id: str | None
) -> TokenPair | None:
    """Spend a refresh token for a new pair of the same app; ``None`` when refused.

    The access token issued with the spent refresh token ends with it."""
    hashed = token_hash(refresh_token)

    async def exchange(tx: Tx) -> TokenPair | None:
        owner = await tx.maybe_one(
            "delete from public.refresh_tokens where token = %s "
            "and expires_at > now() "
            "returning user_id, client_id, access_token, created_at",
            (hashed,),
            "consume refresh token",
        )
        if owner is None:
            return None
        if client_id and owner["client_id"] and client_id != owner["client_id"]:
            return None
        ended = None
        if owner["access_token"] is not None:
            ended = await tx.maybe_one(
                "delete from public.oauth_tokens where token = %s and user_id = %s "
                "returning last_used_at",
                (owner["access_token"], owner["user_id"]),
                "end the access token issued with the refresh token",
            )
        access, refresh = await _store_pair(
            tx,
            str(owner["user_id"]),
            owner["client_id"],
            connected_at=owner["created_at"],
            last_used_at=ended["last_used_at"] if ended else None,
        )
        return TokenPair(access, refresh)

    return await _with_locked_owner("refresh_tokens", "token", hashed, exchange)


async def revoke_member_tokens(user_id: str) -> None:
    """End every access and refresh token and unspent code ``user_id`` holds."""
    async with run(SystemActor()) as tx:
        await lock_member_tokens(tx, user_id)
        for table in ("oauth_tokens", "refresh_tokens", "auth_codes"):
            await tx.execute(
                sql.SQL("delete from {} where user_id = %s").format(
                    sql.Identifier("public", table)
                ),
                (user_id,),
            )


# --- bearer lookups


@dataclass(frozen=True, slots=True)
class UserToken:
    user_id: str
    client_id: str | None
    client_name: str | None
    last_used_at: str | None


async def lookup_oauth_token(token: str) -> UserToken | None:
    """The person a live access token names. Raises when the database cannot say."""
    async with run(SystemActor()) as tx:
        row = await tx.maybe_one(
            _BEARER_LOOKUP_SQL, (token_hash(token),), "lookup oauth token"
        )
    if row is None or not row.get("user_id"):
        return None
    return UserToken(
        user_id=str(row["user_id"]),
        client_id=row["client_id"],
        client_name=row["client_name"],
        last_used_at=row["last_used_at"],
    )


async def touch_token_use(token: str, at: datetime, min_interval_ms: int) -> bool:
    """``touchTokenUse``: records that ``token`` was used at ``at``, unless it already
    was within ``min_interval_ms`` before; the guard is in the statement, so replicas
    racing on one token write once between them."""
    stale_before = at - timedelta(milliseconds=min_interval_ms)
    async with run(SystemActor()) as tx:
        done = await tx.fetch(
            "update public.oauth_tokens set last_used_at = %s where token = %s "
            "and (last_used_at is null or last_used_at <= %s) returning token",
            (at, token_hash(token), stale_before),
        )
    return bool(done)


# A token's last use is recorded at most this often (``TOKEN_USE_INTERVAL_MS``).
TOKEN_USE_INTERVAL_MS = 10 * 60 * 1000


async def record_token_use(token: str, last_used_at: str | None) -> None:
    """``recordTokenUse``: at most once per interval per token, never failing the
    request it rides on. ``last_used_at`` is what the lookup read, so a recently used
    token costs nothing. TS's per-process memory of its own writes is left out: it
    only saves a statement whose own guard already writes once per interval, and it
    would carry over between parity replays that share a token."""
    if last_used_at is not None:
        known = js_date.parse(last_used_at)
        if not math.isnan(known) and clock.now_ms() - known < TOKEN_USE_INTERVAL_MS:
            return
    try:
        await touch_token_use(token, clock.now(), TOKEN_USE_INTERVAL_MS)
    except Exception as error:
        logger.warning("Failed to record token use: %s", type(error).__name__)
