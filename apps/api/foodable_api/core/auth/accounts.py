"""Sign-in and sign-up over ``public.users`` (I6, Q11).

Ports of ``apps/server/src/domain/auth.ts`` (GoTrue's messages and checks),
``domain/signup.ts`` (``FOODABLE_SIGNUP_POLICY``), ``db/invites.ts``'s
``signUpWithInvite`` and ``oauth.ts``'s ``resolveApproveUser``: the same order of
checks, the same texts, the same timing guard (an unknown email still costs a bcrypt
verify against the dummy hash). Every refusal is an ``ApiError`` whose ``detail`` is
the text the login page showed; its code is what the web's ``/login?error=`` names.

Nobody is signed in yet, so all of this runs as the system.
"""

import hashlib
import logging
import re
from dataclasses import dataclass
from typing import Literal

from psycopg import errors as pg_errors

from foodable_api.core.actor import SystemActor
from foodable_api.core.auth.passwords import (
    DUMMY_PASSWORD_HASH,
    hash_password,
    is_bcrypt_hash,
    verify_password,
)
from foodable_api.core.db import run
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.js_text import (
    has_lone_surrogate,
    is_postgres_text,
    js_length,
    js_trim,
    to_usv,
)

logger = logging.getLogger("foodable.auth")

type SignupPolicy = Literal["closed", "invite", "open"]
SIGNUP_POLICIES: tuple[SignupPolicy, ...] = ("closed", "invite", "open")

MIN_PASSWORD_LENGTH = 12

# The login page's own words (apps/server/src/copy/login.ts LOGIN_ERRORS).
INVALID_CREDENTIALS = "Wrong email, username or password."
SIGN_IN_UNAVAILABLE = "Couldn't sign in right now. Try again in a minute."
INVITE_REQUIRED = "An invite code is needed to create an account."
INVALID_INVITE = "That invite code is invalid, expired, or already used."

# GoTrue's (domain/auth.ts), so the same input gets the same message.
SIGNUP_PASSWORD_REQUIRED = "Signup requires a valid password"  # noqa: S105 - a message
WEAK_PASSWORD = f"Password should be at least {MIN_PASSWORD_LENGTH} characters."
EMAIL_REQUIRED = "An email address is required"
EMAIL_TOO_LONG = "An email address is too long"
EMAIL_INVALID_FORMAT = "Unable to validate email address: invalid format"
USER_ALREADY_REGISTERED = "User already registered"

# checkmail.ValidateFormat (GoTrue v2.197.0), applied after trim and lowercase.
_EMAIL_FORMAT = re.compile(
    r"[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*"
)
_USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{1,30}")
_warned_policies: set[str] = set()


def parse_signup_policy(raw: str | None) -> SignupPolicy:
    """``FOODABLE_SIGNUP_POLICY``: closed (the default), invite or open."""
    value = (raw or "").strip().lower()
    for policy in SIGNUP_POLICIES:
        if value == policy:
            return policy
    if value and value not in _warned_policies:
        _warned_policies.add(value)
        logger.warning("[signup] FOODABLE_SIGNUP_POLICY is unknown; using closed")
    return "closed"


def normalize_email(email: str) -> str:
    return js_trim(email).lower()


def auth_email_for_sign_in(raw: str) -> str:
    """The login field's value as a login email: a bare username is
    ``<username>@household.invalid`` (members added by username)."""
    value = js_trim(raw).lower()
    if "@" not in value and _USERNAME.fullmatch(value):
        return f"{value}@household.invalid"
    return value


@dataclass(frozen=True, slots=True)
class SignupDecision:
    ok: bool
    joins: Literal["new-household", "existing-household"] | None = None
    reason: str | None = None


def can_sign_up(
    policy: SignupPolicy, user_count: int, *, invite_valid: bool | None = None
) -> SignupDecision:
    """``canSignUp`` for registering a login (``mode: "register"``)."""
    if user_count == 0 or policy == "open":
        return SignupDecision(True, "new-household")
    if policy == "invite":
        if invite_valid is True:
            return SignupDecision(True, "existing-household")
        return SignupDecision(False, reason="invite-required")
    return SignupDecision(False, reason="signup-closed")


def _validate_new_login(email_lower: str, password: str) -> None:
    # GoTrue checks the password before the email; same order, same message.
    if password == "":
        raise ApiError(Code.weak_password, SIGNUP_PASSWORD_REQUIRED)
    if js_length(password) < MIN_PASSWORD_LENGTH:
        raise ApiError(Code.weak_password, WEAK_PASSWORD)
    if has_lone_surrogate(password):
        # UTF-8 cannot hold it, so no hash can be made of it.
        raise ApiError(Code.weak_password, WEAK_PASSWORD)
    if email_lower == "":
        raise ApiError(Code.invalid_email, EMAIL_REQUIRED)
    if js_length(email_lower) > 255:
        raise ApiError(Code.invalid_email, EMAIL_TOO_LONG)
    if not _EMAIL_FORMAT.fullmatch(email_lower):
        raise ApiError(Code.invalid_email, EMAIL_INVALID_FORMAT)


@dataclass(frozen=True, slots=True)
class NewLogin:
    """A checked login, its password already hashed (``prepare_login``)."""

    email_lower: str
    password_hash: str


async def prepare_login(email: str, password: str) -> NewLogin:
    """Checks a new login and hashes its password, before any transaction: the
    argon2 hash is slow, and must not hold a transaction or a pooled connection."""
    email_lower = normalize_email(email)
    _validate_new_login(email_lower, password)
    return NewLogin(email_lower, await hash_password(password))


async def insert_login(login: NewLogin) -> str:
    """Stores a prepared login (no household) and returns its id; inside an open
    ``run`` it joins that transaction."""
    try:
        async with run(SystemActor()) as tx:
            row = await tx.one(
                "insert into public.users (email, password_hash) values (%s, %s) "
                "returning id",
                (login.email_lower, login.password_hash),
                "insert user",
            )
    except pg_errors.UniqueViolation as error:
        raise ApiError(Code.email_taken, USER_ALREADY_REGISTERED) from error
    return str(row["id"])


async def sign_up(email: str, password: str) -> str:
    """Create a login (no household) and return its id."""
    return await insert_login(await prepare_login(email, password))


async def sign_in(email: str, password: str) -> str:
    """The user id for a matching email and password, else ``invalid_credentials``.

    An unknown email is verified against the dummy hash, so it takes as long as a
    known one. A bcrypt hash is upgraded to argon2id after a successful sign-in.
    """
    email_lower = normalize_email(email)
    user = None
    # An email Postgres text cannot hold (a NUL, a lone surrogate) has no login; it
    # is still checked against the dummy hash, so it takes as long as any other.
    if is_postgres_text(email_lower):
        async with run(SystemActor()) as tx:
            user = await tx.maybe_one(
                "select id, email, password_hash from public.users "
                "where lower(email) = %s",
                (email_lower,),
                "find user by email",
            )
    stored = (user or {}).get("password_hash") or DUMMY_PASSWORD_HASH
    ok = await verify_password(password, stored)
    if user is None or not user.get("email") or not ok:
        raise ApiError(Code.invalid_credentials, INVALID_CREDENTIALS)
    user_id = str(user["id"])
    if user.get("password_hash") and is_bcrypt_hash(user["password_hash"]):
        try:
            upgraded = await hash_password(password)
            async with run(SystemActor()) as tx:
                await tx.execute(
                    "update public.users set password_hash = %s, updated_at = now() "
                    "where id = %s",
                    (upgraded, user_id),
                )
        except Exception as error:
            logger.warning("[auth] password rehash failed: %s", error)
    return user_id


async def _user_count() -> int:
    async with run(SystemActor()) as tx:
        row = await tx.one(
            "select count(*)::int as n from public.users", None, "count users"
        )
    return int(row["n"])


async def _account_exists(email: str) -> bool:
    if not is_postgres_text(normalize_email(email)):
        return False  # no login has one; sign_up refuses it as an invalid email
    async with run(SystemActor()) as tx:
        found = await tx.maybe_one(
            "select id from public.users where lower(email) = %s",
            (normalize_email(email),),
            "find user by email",
        )
    return found is not None


def hash_invite_code(code: str) -> str:
    # TS hashes the UTF-8 of the JS string, a lone surrogate as U+FFFD.
    return hashlib.sha256(to_usv(code).encode("utf-8")).hexdigest()


async def _invite_is_valid(code: str) -> bool:
    trimmed = js_trim(code)
    if not trimmed:
        return False
    async with run(SystemActor()) as tx:
        found = await tx.maybe_one(
            "select id from public.household_invites where code_hash = %s "
            "and used_at is null and expires_at > now()",
            (hash_invite_code(trimmed),),
            "peek invite",
        )
    return found is not None


def display_name_from_login(email: str) -> str:
    local = email.split("@")[0] if "@" in email else email
    trimmed = js_trim(local)
    return trimmed[:80] if trimmed else "Member"


async def sign_up_with_invite(code: str, email: str, password: str) -> str:
    """Claim the invite, create the login and add the member, all or nothing."""
    trimmed = js_trim(code)
    if not trimmed:
        raise ApiError(Code.invalid_invite, INVALID_INVITE)
    async with run(SystemActor()) as tx:
        claimed = await tx.maybe_one(
            "update public.household_invites set used_at = now() "
            "where code_hash = %s and used_at is null and expires_at > now() "
            "returning id, household_id",
            (hash_invite_code(trimmed),),
            "claim invite",
        )
        if claimed is None:
            raise ApiError(Code.invalid_invite, INVALID_INVITE)
        user_id = await sign_up(email, password)
        await tx.execute(
            "select public.add_household_member(p_household_id => %s::uuid, "
            "p_auth_user_id => %s::uuid, p_display_name => %s)",
            (claimed["household_id"], user_id, display_name_from_login(email)),
        )
        await tx.execute(
            "update public.household_invites set used_by = %s::uuid where id = %s::uuid",
            (user_id, claimed["id"]),
        )
    return user_id


async def register(
    email: str, password: str, invite_code: str | None, policy: SignupPolicy
) -> str:
    """Create a login as ``policy`` allows: open, the first login, or an invite.

    An email that already has a login gets the plain wrong-credentials answer, as
    the login form gives it (``registerAfterFailedSignIn``), and an invite is never
    claimed for it: a different answer would tell who has an account. The check runs
    only once the policy would let the email in, so a refused code or a closed
    signup answers the same for every email."""
    count = await _user_count()
    code = js_trim(invite_code or "")
    invite_valid = await _invite_is_valid(code) if policy == "invite" and code else None
    decision = can_sign_up(policy, count, invite_valid=invite_valid)
    if not decision.ok:
        if decision.reason == "invite-required":
            if code:
                raise ApiError(Code.invalid_invite, INVALID_INVITE)
            raise ApiError(Code.invite_required, INVITE_REQUIRED)
        raise ApiError(Code.signup_closed)
    if await _account_exists(email):
        raise ApiError(Code.invalid_credentials, INVALID_CREDENTIALS)
    try:
        if decision.joins == "existing-household":
            return await sign_up_with_invite(code, email, password)
        return await sign_up(email, password)
    except ApiError as refused:
        # Registered a moment ago, between the check and the insert.
        if refused.code is Code.email_taken:
            raise ApiError(Code.invalid_credentials, INVALID_CREDENTIALS) from None
        raise


async def approve(
    email: str, password: str, invite_code: str | None, policy: SignupPolicy
) -> str:
    """The login form's one button: sign in, or register a new email as the policy
    allows (``resolveApproveUser``). An existing login always gets the plain
    wrong-credentials answer whatever the invite field holds."""
    try:
        count = await _user_count()
        if count == 0:
            try:
                return await sign_in(email, password)
            except ApiError:
                return await sign_up(email, password)
        try:
            return await sign_in(email, password)
        except ApiError as refused:
            if refused.code is not Code.invalid_credentials:
                raise
        if policy == "closed":
            raise ApiError(Code.invalid_credentials, INVALID_CREDENTIALS)
        if await _account_exists(email):
            raise ApiError(Code.invalid_credentials, INVALID_CREDENTIALS)
        try:
            return await register(email, password, invite_code, policy)
        except ApiError as refused:
            # Closed to this email, or it was registered a moment ago: the same plain
            # answer an existing login gets, so the form never says who has one.
            if refused.code in (Code.signup_closed, Code.email_taken):
                raise ApiError(Code.invalid_credentials, INVALID_CREDENTIALS) from None
            raise
    except ApiError:
        raise
    except Exception as error:
        # The database is down or timed out: never a wrong password.
        logger.error("[auth] sign-in unavailable: %s", type(error).__name__)
        raise ApiError(Code.sign_in_unavailable, SIGN_IN_UNAVAILABLE) from error
