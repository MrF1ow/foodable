"""core/auth/viewer.py: ``viewer``, ``member_viewer`` and ``require_action`` (I5)."""

from typing import Any

import pytest
from fastapi import APIRouter, Depends

from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.auth.viewer import Viewer, member_viewer, require_action
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    RealDb,
    auth_app,
    seed_household,
    served,
)

probe = APIRouter(prefix="/api/v1/probes")


@probe.get("/members", operation_id="probes_list_members")
async def members_only(found: Viewer = Depends(member_viewer)) -> dict[str, Any]:  # noqa: B008
    return {"household": found.household_id, "role": found.role}


@probe.get(
    "/managers",
    operation_id="probes_list_managers",
    dependencies=[require_action("household.manage")],
)
async def managers_only() -> dict[str, bool]:
    return {"ok": True}


@pytest.fixture
def app(real_db: RealDb) -> Any:
    seed_household(real_db)
    built = auth_app(real_db)
    built.include_router(probe)
    return built


async def as_person(real: RealDb, app: Any, user_id: str, path: str) -> Any:
    token = await create_session(user_id, None, None)
    async with served(app, real) as client:
        client.cookies.set("nm_session", token)
        return await client.get(path)


async def test_no_session_is_401_unauthenticated(real_db: RealDb, app: Any) -> None:
    async with served(app, real_db) as client:
        res = await client.get("/api/v1/probes/members")
    assert (res.status_code, res.json()["code"]) == (401, "unauthenticated")
    assert "set-cookie" not in res.headers


async def test_a_dead_session_cookie_is_401_and_cleared(
    real_db: RealDb, app: Any
) -> None:
    async with served(app, real_db) as client:
        client.cookies.set("nm_session", "revoked-or-made-up")
        res = await client.get("/api/v1/probes/members")
    assert res.status_code == 401
    assert res.headers["set-cookie"].startswith("nm_session=; ")


async def test_a_leftover_nm_site_is_cleared_beside_a_live_session(
    real_db: RealDb, app: Any
) -> None:
    """QA's repro: a browser with both cookies is signed in by ``nm_session`` and
    loses the Bun app's ``nm_site`` on that same answer, slid or not."""
    token = await create_session(MEMBER_ID, None, None)
    async with served(app, real_db) as client:
        res = await client.get(
            "/api/v1/probes/members",
            headers={"cookie": f"nm_session={token}; nm_site=v1.abc.123.def"},
        )
    assert res.status_code == 200
    assert res.headers.get_list("set-cookie") == [
        "nm_site=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
    ]


async def test_a_member_route_answers_a_member_and_refuses_a_person_without_one(
    real_db: RealDb, app: Any
) -> None:
    ok = await as_person(real_db, app, MEMBER_ID, "/api/v1/probes/members")
    assert ok.json() == {"household": HOUSEHOLD_ID, "role": "member"}
    none = await as_person(real_db, app, LONER_ID, "/api/v1/probes/members")
    assert (none.status_code, none.json()["code"]) == (403, "no_household")


async def test_require_action_goes_through_can(real_db: RealDb, app: Any) -> None:
    admin = await as_person(real_db, app, ADMIN_ID, "/api/v1/probes/managers")
    assert admin.json() == {"ok": True}
    member = await as_person(real_db, app, MEMBER_ID, "/api/v1/probes/managers")
    assert member.status_code == 403
    assert member.json()["code"] == "forbidden"
    assert (
        member.json()["detail"] == "Only the household owner or an admin can do that."
    )


async def test_a_slid_session_sends_its_cookie_again_with_a_fresh_max_age(
    real_db: RealDb, app: Any
) -> None:
    token = await create_session(MEMBER_ID, None, None)
    # Fresh: nothing to slide, so no cookie on the answer.
    async with served(app, real_db) as client:
        client.cookies.set("nm_session", token)
        fresh = await client.get("/api/v1/probes/members")
    assert "set-cookie" not in fresh.headers
    real_db.execute(
        "update public.site_sessions set last_seen_at = now() - interval '2 minutes'"
    )
    async with served(app, real_db) as client:
        client.cookies.set("nm_session", token)
        slid = await client.get("/api/v1/probes/members")
    cookie = slid.headers["set-cookie"]
    assert cookie.startswith("nm_session=")
    assert "Max-Age=2592000" in cookie
    assert "HttpOnly" in cookie


async def test_a_session_slid_for_an_https_visitor_through_the_web_keeps_secure(
    real_db: RealDb, app: Any
) -> None:
    """QA's repro, with ``PUBLIC_ORIGIN`` unset: the web asks for an https visitor
    (``X-Foodable-Client-Proto: https``, from its private address) and relays the
    re-issued cookie, which must keep ``Secure``; from a peer the api does not trust
    the header changes nothing."""
    token = await create_session(MEMBER_ID, None, None)
    said = {"x-foodable-client-proto": "https"}
    slide = "update public.site_sessions set last_seen_at = now() - interval '2 days'"
    real_db.execute(slide)
    async with served(app, real_db) as client:
        client.cookies.set("nm_session", token)
        through_web = await client.get("/api/v1/probes/members", headers=said)
    assert through_web.status_code == 200
    assert "; Secure" in through_web.headers["set-cookie"]
    real_db.execute(slide)
    untrusted = auth_app(real_db, TRUSTED_PROXY_CIDRS="none")
    untrusted.include_router(probe)
    async with served(untrusted, real_db) as client:
        client.cookies.set("nm_session", token)
        spoofed = await client.get("/api/v1/probes/members", headers=said)
    assert spoofed.headers["set-cookie"].startswith("nm_session=")
    assert "Secure" not in spoofed.headers["set-cookie"]


async def test_a_signed_in_request_stamps_last_seen_at_most_hourly(
    real_db: RealDb, app: Any
) -> None:
    real_db.execute(
        "update public.users set last_seen_at = now() - interval '2 hours' "
        "where id = %s",
        (MEMBER_ID,),
    )
    await as_person(real_db, app, MEMBER_ID, "/api/v1/probes/members")
    age = real_db.scalar(
        "select extract(epoch from now() - last_seen_at)::int "
        "from public.users where id = %s",
        (MEMBER_ID,),
    )
    assert age < 60
    real_db.execute(
        "update public.users set last_seen_at = now() - interval '10 minutes' "
        "where id = %s",
        (MEMBER_ID,),
    )
    await as_person(real_db, app, MEMBER_ID, "/api/v1/probes/members")
    kept = real_db.scalar(
        "select extract(epoch from now() - last_seen_at)::int "
        "from public.users where id = %s",
        (MEMBER_ID,),
    )
    assert kept >= 9 * 60


@pytest.mark.parametrize(
    ("policy", "actions"),
    [("open", ["household.create"]), ("closed", []), ("invite", [])],
)
async def test_a_loner_may_create_a_household_only_as_the_policy_allows(
    real_db: RealDb, policy: str, actions: list[str]
) -> None:
    seed_household(real_db)
    built = auth_app(real_db, FOODABLE_SIGNUP_POLICY=policy)
    me = await as_person(real_db, built, LONER_ID, "/api/v1/me")
    assert me.json()["allowed_actions"] == actions


async def test_the_first_person_may_create_the_deploys_household_under_any_policy(
    real_db: RealDb,
) -> None:
    real_db.execute(
        "insert into public.users (id, email) values (%s, 'first@example.invalid')",
        (LONER_ID,),
    )
    built = auth_app(real_db, FOODABLE_SIGNUP_POLICY="closed")
    me = await as_person(real_db, built, LONER_ID, "/api/v1/me")
    assert me.json()["allowed_actions"] == ["household.create"]
