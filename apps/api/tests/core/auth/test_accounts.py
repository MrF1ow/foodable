"""core/auth/accounts.py: sign-in and sign-up as ``domain/auth.test.ts`` and the
``resolveApproveUser`` cases of ``oauth.test.ts`` pin them, against real tables."""

import hashlib
from unittest.mock import patch

import pytest

from foodable_api.core.auth import accounts
from foodable_api.core.auth.accounts import (
    EMAIL_INVALID_FORMAT,
    INVALID_CREDENTIALS,
    INVALID_INVITE,
    INVITE_REQUIRED,
    SIGNUP_PASSWORD_REQUIRED,
    USER_ALREADY_REGISTERED,
    WEAK_PASSWORD,
    approve,
    auth_email_for_sign_in,
    hash_invite_code,
    normalize_email,
    parse_signup_policy,
    sign_in,
    sign_up,
)
from foodable_api.core.auth.passwords import hash_password
from foodable_api.core.errors import ApiError, Code
from tests.core.conftest import (
    HOUSEHOLD_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    seed_household,
)

GOOD = "a long enough password"
TS_BCRYPT = "$2b$10$Noy0WTqvnX.q5rO2iLcx6O4IrNAi0g8HYJTT2wcTyGGTgpFmApo06"


def refused(code: Code, detail: str | None = None) -> pytest.RaisesExc[ApiError]:
    return pytest.raises(
        ApiError,
        check=lambda e: e.code is code and (detail is None or e.detail == detail),
    )  # pyright: ignore[reportUnknownLambdaType]


async def with_password(real: RealDb, user_id: str, password: str = GOOD) -> None:
    real.execute(
        "update public.users set password_hash = %s where id = %s",
        (await hash_password(password), user_id),
    )


def test_emails_are_trimmed_and_lowercased_and_a_username_is_its_login_email() -> None:
    assert normalize_email("  Ada@Example.COM ") == "ada@example.com"
    assert auth_email_for_sign_in(" Ada ") == "ada@household.invalid"
    assert auth_email_for_sign_in("ada@example.com") == "ada@example.com"


def test_the_signup_policy_is_closed_unless_set_to_a_known_one() -> None:
    assert parse_signup_policy(None) == "closed"
    assert parse_signup_policy(" OPEN ") == "open"
    assert parse_signup_policy("invite") == "invite"
    assert parse_signup_policy("everyone") == "closed"


@pytest.mark.parametrize(
    ("email", "password", "code", "detail"),
    [
        ("a@b.co", "", Code.weak_password, SIGNUP_PASSWORD_REQUIRED),
        ("a@b.co", "short", Code.weak_password, WEAK_PASSWORD),
        # the password is checked before the email, as GoTrue does
        ("not an email", "short", Code.weak_password, WEAK_PASSWORD),
        ("not an email", GOOD, Code.invalid_email, EMAIL_INVALID_FORMAT),
        ("a@-b.co", GOOD, Code.invalid_email, EMAIL_INVALID_FORMAT),
    ],
)
async def test_sign_up_refuses_with_gotrues_messages(
    real_db: RealDb, email: str, password: str, code: Code, detail: str
) -> None:
    with refused(code, detail):
        await sign_up(email, password)


# Computed by TS in bun 1.4.4: ``normalizeEmail`` (``trim().toLowerCase()``) and
# ``password.length``. JS trims U+FEFF and keeps U+001C and U+0085; Python's
# ``str.strip`` does the opposite. A password's length is in UTF-16 units.
JS_TRIMMED = [
    ("\ufeffBom@Example.com", "bom@example.com"),
    (" A@B.co\u0085", "a@b.co\u0085"),
    ("\u001ca@b.co", "\u001ca@b.co"),
    ("\u3000Ada\u2029", "ada@household.invalid"),
]


def test_emails_are_trimmed_of_what_js_trim_strips_and_nothing_else() -> None:
    for raw, expected in JS_TRIMMED[:3]:
        assert normalize_email(raw) == expected
    raw, expected = JS_TRIMMED[3]
    assert auth_email_for_sign_in(raw) == expected
    assert auth_email_for_sign_in("\ufeffAda@Example.com") == "ada@example.com"


async def test_a_password_is_long_enough_in_utf16_units_as_ts_counts_it(
    real_db: RealDb,
) -> None:
    # TS: "😀" * 6 has length 12 and signs up; "😀" * 5 + "a" has 11 and does not.
    assert await sign_up("\ufeffemoji@example.com", "😀" * 6)
    with refused(Code.weak_password, WEAK_PASSWORD):
        await sign_up("emoji2@example.com", "😀" * 5 + "a")
    assert (
        real_db.scalar(
            "select count(*) from public.users where email = 'emoji@example.com'"
        )
        == 1
    )


async def test_a_duplicate_email_is_already_registered(real_db: RealDb) -> None:
    await sign_up("Dup@Example.com", GOOD)
    with refused(Code.email_taken, USER_ALREADY_REGISTERED):
        await sign_up("dup@example.com", GOOD)


async def test_sign_in_matches_case_insensitively_and_refuses_a_wrong_password(
    real_db: RealDb,
) -> None:
    user_id = await sign_up("ada@example.com", GOOD)
    assert await sign_in("ADA@example.com", GOOD) == user_id
    with refused(Code.invalid_credentials, INVALID_CREDENTIALS):
        await sign_in("ada@example.com", GOOD + "!")


async def test_an_unknown_email_still_verifies_the_dummy_hash(real_db: RealDb) -> None:
    seen: list[str] = []
    real_verify = accounts.verify_password

    async def spy(password: str, stored: str) -> bool:
        seen.append(stored)
        return await real_verify(password, stored)

    with (
        patch.object(accounts, "verify_password", spy),
        refused(Code.invalid_credentials),
    ):
        await sign_in("nobody@example.com", GOOD)
    assert seen == [accounts.DUMMY_PASSWORD_HASH]


async def test_a_ts_bcrypt_hash_signs_in_and_is_upgraded_to_argon2id(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    real_db.execute(
        "update public.users set password_hash = %s where id = %s",
        (TS_BCRYPT, MEMBER_ID),
    )
    assert await sign_in("member@example.invalid", "parity-password") == MEMBER_ID
    stored = real_db.scalar(
        "select password_hash from public.users where id = %s", (MEMBER_ID,)
    )
    assert stored.startswith("$argon2id$")
    assert await sign_in("member@example.invalid", "parity-password") == MEMBER_ID


# --- approve: the login form's one button (resolveApproveUser)


async def test_the_first_login_may_sign_up_after_a_failed_sign_in(
    real_db: RealDb,
) -> None:
    user_id = await approve("first@example.com", GOOD, None, "closed")
    assert real_db.scalar(
        "select email from public.users where id = %s", (user_id,)
    ) == ("first@example.com")


async def test_a_wrong_password_after_the_owner_exists_never_signs_up(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    await with_password(real_db, OWNER_ID)
    for policy in ("closed", "invite", "open"):
        with refused(Code.invalid_credentials, INVALID_CREDENTIALS):
            await approve("owner@example.invalid", "wrong password!!", None, policy)
    assert real_db.scalar("select count(*) from public.users") == 5


async def test_existing_users_still_sign_in_after_signup_closes(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    await with_password(real_db, MEMBER_ID)
    assert await approve("member@example.invalid", GOOD, None, "closed") == MEMBER_ID


async def test_closed_known_and_unknown_emails_get_the_same_answer_with_no_lookup(
    real_db: RealDb,
) -> None:
    seed_household(real_db)

    async def no_lookup(_: str) -> bool:
        raise AssertionError("closed policy looked an account up")

    with patch.object(accounts, "_account_exists", no_lookup):
        for email in ("owner@example.invalid", "stranger@example.com"):
            with refused(Code.invalid_credentials, INVALID_CREDENTIALS):
                await approve(email, GOOD, "junk-code", "closed")


async def test_open_policy_allows_a_second_sign_up(real_db: RealDb) -> None:
    seed_household(real_db)
    user_id = await approve("second@example.com", GOOD, None, "open")
    assert (
        real_db.scalar(
            "select count(*) from public.household_members where user_id = %s",
            (user_id,),
        )
        == 0
    )


async def test_invite_policy_signs_up_once_with_a_valid_code(real_db: RealDb) -> None:
    seed_household(real_db)
    code = "invite-code-123"
    real_db.execute(
        "insert into public.household_invites (household_id, code_hash, expires_at) "
        "values (%s, %s, now() + interval '7 days')",
        (HOUSEHOLD_ID, hashlib.sha256(code.encode()).hexdigest()),
    )
    user_id = await approve("joiner@example.com", GOOD, f" {code} ", "invite")
    assert real_db.rows(
        "select household_id::text, role, display_name from public.household_members "
        "where user_id = %s",
        (user_id,),
    ) == [(HOUSEHOLD_ID, "member", "joiner")]
    assert (
        real_db.scalar("select used_by::text from public.household_invites") == user_id
    )
    with refused(Code.invalid_invite, INVALID_INVITE):
        await approve("another@example.com", GOOD, code, "invite")


async def test_invite_policy_tells_a_new_email_a_code_is_needed_or_bad(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    with refused(Code.invite_required, INVITE_REQUIRED):
        await approve("new@example.com", GOOD, None, "invite")
    with refused(Code.invalid_invite, INVALID_INVITE):
        await approve("new@example.com", GOOD, "no-such-code", "invite")


async def test_an_outage_is_never_reported_as_a_wrong_password(real_db: RealDb) -> None:
    async def down() -> int:
        raise ConnectionError("database is down")

    with patch.object(accounts, "_user_count", down), refused(Code.sign_in_unavailable):
        await approve("a@example.com", GOOD, None, "open")


def test_an_invite_code_with_a_lone_surrogate_hashes_as_ts_hashes_it() -> None:
    # hashInviteCode("INV-\ud800") in bun 1.4.4: the surrogate is hashed as U+FFFD.
    assert hash_invite_code("INV-\ud800") == (
        "876142bc1bc979be36e7142388af26d31a1379773838bab2bd3de6b8962f2cb6"
    )
