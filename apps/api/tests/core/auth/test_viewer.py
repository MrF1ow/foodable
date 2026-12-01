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
