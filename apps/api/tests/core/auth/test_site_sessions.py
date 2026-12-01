"""core/auth/site_sessions.py: DB-backed browser sessions (I6, Q13, Q66, Q78)."""

import re
from pathlib import Path

from foodable_api.core.auth.site_sessions import (
    SESSION_COOKIE,
    clear_session_cookie,
    clear_v1_cookie,
    create_session,
    new_session_token,
    read_session,
    revoke_all_sessions,
    revoke_session,
    session_cookie,
    session_id_for,
    sweep_sessions,
)
from foodable_api.version import repo_root
from tests.core.conftest import (
    HOUSEHOLD_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    seed_household,
)

MIGRATION = (
    repo_root() / "db" / "migrations" / "20261201100000_create_site_sessions.sql"
)


def test_a_token_is_32_random_bytes_in_base64url_and_the_row_keeps_only_its_hash() -> (
    None
):
    token = new_session_token()
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
    assert token != new_session_token()
    assert re.fullmatch(r"[0-9a-f]{64}", session_id_for(token))


def test_the_cookie_is_httponly_and_lax_with_secure_only_on_https() -> None:
    # site-session.test.ts:110, for nm_session (Q66)
    header = session_cookie("tok", secure=False)
    assert f"{SESSION_COOKIE}=tok" in header
    assert "HttpOnly" in header
    assert "SameSite=Lax" in header
    assert "Path=/" in header
    assert "Max-Age=2592000" in header
    assert "Secure" not in header
    assert session_cookie("tok", secure=True).endswith("; Secure")


def test_clearing_names_the_same_attributes_with_max_age_0() -> None:
    assert clear_session_cookie(False) == (
        "nm_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
    )
    assert clear_v1_cookie(True) == (
        "nm_site=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0; Secure"
    )


async def test_a_session_reads_back_until_it_is_revoked(real_db: RealDb) -> None:
    seed_household(real_db)
    token = await create_session(MEMBER_ID, HOUSEHOLD_ID, "pytest/1")
    live = await read_session(token)
    assert live is not None
    assert live.user_id == MEMBER_ID
    assert (
        real_db.scalar(
            "select user_agent from public.site_sessions where id = %s",
            (session_id_for(token),),
        )
        == "pytest/1"
    )
    assert (
        real_db.scalar(
            "select count(*) from public.site_sessions where id = %s", (token,)
        )
        == 0
    )
    assert await revoke_session(token)
    assert await read_session(token) is None
    assert not await revoke_session(token)


async def test_an_unknown_expired_or_oversized_token_reads_as_nobody(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    token = await create_session(MEMBER_ID, None, None)
    real_db.execute(
        "update public.site_sessions set expires_at = now() - interval '1 s'"
    )
    assert await read_session(token) is None
    assert await read_session("nope") is None
    assert await read_session("x" * 500) is None
    assert await read_session(None) is None


async def test_use_slides_the_expiry_thirty_days_from_now(real_db: RealDb) -> None:
    seed_household(real_db)
    token = await create_session(MEMBER_ID, None, None)
    real_db.execute(
        "update public.site_sessions set last_seen_at = now() - interval '2 days', "
        "expires_at = now() + interval '28 days'"
    )
    await read_session(token)
    left = real_db.scalar(
        "select extract(epoch from expires_at - now())::int from public.site_sessions"
    )
    assert 30 * 86400 - 60 < left <= 30 * 86400


async def test_revoke_all_ends_every_live_session_of_one_person(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    mine = [await create_session(MEMBER_ID, None, None) for _ in range(3)]
    theirs = await create_session(OWNER_ID, None, None)
    assert await revoke_all_sessions(MEMBER_ID) == 3
    for token in mine:
        assert await read_session(token) is None
    assert await read_session(theirs) is not None
    assert await revoke_all_sessions(MEMBER_ID) == 0


async def test_deleting_the_person_deletes_their_sessions(real_db: RealDb) -> None:
    seed_household(real_db)
    await create_session(MEMBER_ID, HOUSEHOLD_ID, None)
    real_db.execute("delete from public.users where id = %s", (MEMBER_ID,))
    assert real_db.scalar("select count(*) from public.site_sessions") == 0


async def test_the_sweep_drops_expired_and_long_revoked_sessions(
    real_db: RealDb,
) -> None:
    seed_household(real_db)
    keep = await create_session(MEMBER_ID, None, None)
    await create_session(MEMBER_ID, None, None)
    await create_session(MEMBER_ID, None, None)
    real_db.execute(
        "update public.site_sessions set expires_at = now() - interval '1 s' "
        "where id <> %s and revoked_at is null and id = (select min(id) from "
        "public.site_sessions where id <> %s)",
        (session_id_for(keep), session_id_for(keep)),
    )
    real_db.execute(
        "update public.site_sessions set revoked_at = now() - interval '2 days' "
        "where id <> %s and expires_at > now()",
        (session_id_for(keep),),
    )
    assert await sweep_sessions() == 2
    assert await read_session(keep) is not None


def test_the_migrations_apply_again_over_their_own_tables(real_db: RealDb) -> None:
    # Q25: a rollback deletes the ledger rows and a re-cutover applies both again.
    flags = MIGRATION.with_name("20261201100100_create_feature_flag_values.sql")
    for path in (MIGRATION, flags):
        real_db.execute(Path(path).read_text("utf-8"))
    assert (
        real_db.scalar(
            "select count(*) from pg_policies where tablename = 'feature_flag_values'"
        )
        == 1
    )
