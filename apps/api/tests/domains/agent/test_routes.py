"""``/api/v1/agent``: Settings > AI connections' Recent changes and Undo, against
real Postgres, and the records each server writes read back in the other.

Any member reads the household's changes; the owner may undo any of them, a member
only the ones an agent made as them; a change is put back for 24 hours, once, and
not after its rows changed since (``undoAgentAction``).
"""

from pathlib import Path
from typing import Any

import pytest

from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.guard import ToolCaller
from foodable_api.domains.water import service as water
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    seed_household,
    served,
)
from tests.support.ts_server import run_ts, user_actor

ACTIONS = "/api/v1/agent/actions"
WATER_1 = "00000000-0000-4000-8000-0e0000000901"
WATER_2 = "00000000-0000-4000-8000-0e0000000902"


@pytest.fixture
def seeded(real_db: RealDb) -> RealDb:
    """The household, every member's own switch on, and a water entry each for the
    member and the owner."""
    seed_household(real_db)
    real_db.execute("update public.household_members set agents_can_delete = true")
    real_db.execute(
        "insert into public.water_log (id, user_id, amount_ml, logged_at) values "
        "(%s, %s, 250, now() - interval '1 hour'), "
        "(%s, %s, 400, now() - interval '1 hour')",
        (WATER_1, MEMBER_ID, WATER_2, OWNER_ID),
    )
    return real_db


async def call(real: RealDb, user_id: str, method: str, path: str) -> Any:
    token = await create_session(user_id, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, path)


async def agent_deletes(real: RealDb) -> tuple[str, str]:
    """The member's agent deletes the member's water; the household token the
    owner's. Returns the two actions' ids, member's first."""
    await water.delete_water_as_agent(
        ToolCaller(UserActor(MEMBER_ID, HOUSEHOLD_ID), client="Claude"),
        MEMBER_ID,
        WATER_1,
    )
    await water.delete_water_as_agent(
        ToolCaller(HouseholdActor(HOUSEHOLD_ID)), OWNER_ID, WATER_2
    )
    rows = real.rows(
        "select id::text from public.agent_actions order by created_at, id"
    )
    by_member = real.scalar(
        "select id::text from public.agent_actions where member_id = %s", (MEMBER_ID,)
    )
    other = next(r[0] for r in rows if r[0] != by_member)
    return by_member, other


def water_ids(real: RealDb) -> list[str]:
    return [
        r[0] for r in real.rows("select id::text from public.water_log order by id")
    ]


async def test_recent_changes_say_who_may_undo_each(seeded: RealDb) -> None:
    by_member, by_token = await agent_deletes(seeded)
    as_member = (await call(seeded, MEMBER_ID, "GET", ACTIONS)).json()["actions"]
    assert {a["id"]: a["may_undo"] for a in as_member} == {
        by_member: True,
        by_token: False,
    }
    mine = next(a for a in as_member if a["id"] == by_member)
    assert (mine["member_id"], mine["connection"], mine["tool"], mine["can_undo"]) == (
        MEMBER_ID,
        "Claude",
        "delete_water",
        True,
    )
    assert mine["summary"] == f"Deleted water entry {WATER_1}"
    as_owner = (await call(seeded, OWNER_ID, "GET", ACTIONS)).json()["actions"]
    assert {a["id"]: a["may_undo"] for a in as_owner} == {
        by_member: True,
        by_token: True,
    }
    as_admin = (await call(seeded, ADMIN_ID, "GET", ACTIONS)).json()["actions"]
    assert {a["id"]: a["may_undo"] for a in as_admin} == {
        by_member: False,
        by_token: False,
    }


async def test_no_one_outside_the_household_reads_or_undoes_its_changes(
    seeded: RealDb,
) -> None:
    by_member, _ = await agent_deletes(seeded)
    stranger = await call(seeded, OTHER_OWNER_ID, "GET", ACTIONS)
    assert stranger.status_code == 200
    assert stranger.json()["actions"] == []
    refused = await call(seeded, OTHER_OWNER_ID, "POST", f"{ACTIONS}/{by_member}/undo")
    assert refused.status_code == 404
    assert (await call(seeded, LONER_ID, "GET", ACTIONS)).status_code == 403
    async with served(auth_app(seeded), seeded) as client:
        assert (await client.get(ACTIONS)).status_code == 401
    assert WATER_1 not in water_ids(seeded)


async def test_the_member_undoes_their_own_change_once(seeded: RealDb) -> None:
    by_member, by_token = await agent_deletes(seeded)
    # Another member may not: the change is not theirs to put back.
    admin = await call(seeded, ADMIN_ID, "POST", f"{ACTIONS}/{by_member}/undo")
    assert (admin.status_code, admin.json()["detail"]) == (
        404,
        "That change was not found.",
    )
    member_on_token = await call(
        seeded, MEMBER_ID, "POST", f"{ACTIONS}/{by_token}/undo"
    )
    assert member_on_token.status_code == 404
    done = await call(seeded, MEMBER_ID, "POST", f"{ACTIONS}/{by_member}/undo")
    assert done.status_code == 200
    assert done.json() == {
        "status": "undone",
        "message": f"Undone: Deleted water entry {WATER_1}",
    }
    assert WATER_1 in water_ids(seeded)
    again = await call(seeded, MEMBER_ID, "POST", f"{ACTIONS}/{by_member}/undo")
    assert (again.status_code, again.json()["detail"]) == (
        409,
        "That change was already undone.",
    )
    # The owner may put back the household token's change.
    owner = await call(seeded, OWNER_ID, "POST", f"{ACTIONS}/{by_token}/undo")
    assert owner.status_code == 200
    assert WATER_2 in water_ids(seeded)
    unknown = await call(seeded, OWNER_ID, "POST", f"{ACTIONS}/not-a-uuid/undo")
    assert unknown.status_code == 404


async def test_an_undo_past_its_24_hours_or_after_the_rows_changed_is_refused(
    seeded: RealDb,
) -> None:
    by_member, by_token = await agent_deletes(seeded)
    seeded.execute(
        "update public.agent_actions set undo_expires_at = now() - interval '1 second' "
        "where id = %s",
        (by_member,),
    )
    expired = await call(seeded, MEMBER_ID, "POST", f"{ACTIONS}/{by_member}/undo")
    assert (expired.status_code, expired.json()["detail"]) == (
        409,
        "The 24 hours to undo that change have passed.",
    )
    # A new row with the deleted one's id: the change can no longer be put back.
    seeded.execute(
        "insert into public.water_log (id, user_id, amount_ml, logged_at) "
        "values (%s, %s, 999, now())",
        (WATER_2, OWNER_ID),
    )
    conflict = await call(seeded, OWNER_ID, "POST", f"{ACTIONS}/{by_token}/undo")
    assert conflict.status_code == 409
    assert (
        seeded.scalar(
            "select amount_ml from public.water_log where id = %s", (WATER_2,)
        )
        == 999
    )


TS_LIST = """
const { listAgentActions } = await import(src + "/domain/agent-actions.ts");
const { liveAgentActionDeps } = await import(src + "/db/agent-actions.ts");
const entries = await listAgentActions(liveAgentActionDeps(), input.householdId, {
    limit: 50,
});
return entries.map((e) => ({
    id: e.id, member_id: e.memberId, connection: e.connection, tool: e.tool,
    summary: e.summary, created_at: e.createdAt, undo_expires_at: e.undoExpiresAt,
    undone_at: e.undoneAt, can_undo: e.canUndo,
}));
"""

TS_DELETE = """
const { withAgentAction } = await import(src + "/domain/agent-actions.ts");
const { liveAgentActionDeps } = await import(src + "/db/agent-actions.ts");
const { deleteWater } = await import(src + "/db/nutrition.ts");
const { action } = await withAgentAction(
    liveAgentActionDeps(),
    { householdId: input.householdId, memberId: input.userId, connection: "Grok",
      personId: input.userId, role: "member" },
    { tool: "delete_water", summary: "Deleted water entry " + input.waterId },
    async (rec) => {
        await rec.captureByIds("water_log", [input.waterId], "deleted");
        return deleteWater(input.userId, input.waterId);
    },
);
return action.id;
"""

TS_UNDO = """
const { undoAgentAction } = await import(src + "/domain/agent-actions.ts");
const { liveAgentActionDeps } = await import(src + "/db/agent-actions.ts");
return await undoAgentAction(liveAgentActionDeps(), {
    householdId: input.householdId, userId: input.userId, actionId: input.actionId,
    now: new Date(),
});
"""


def ts(real: RealDb, tmp_path: Path, body: str, user_id: str, **input_: Any) -> Any:
    return run_ts(
        real.owner_url,
        real.app_url,
        tmp_path,
        body,
        actor=user_actor(user_id, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        userId=user_id,
        **input_,
    )


async def test_an_action_the_api_records_reads_and_undoes_the_same_in_typescript(
    seeded: RealDb, tmp_path: Path
) -> None:
    by_member, _ = await agent_deletes(seeded)
    listed = (await call(seeded, OWNER_ID, "GET", ACTIONS)).json()["actions"]
    from_ts = ts(seeded, tmp_path, TS_LIST, OWNER_ID)
    assert from_ts == [{k: v for k, v in a.items() if k != "may_undo"} for a in listed]
    undone = ts(seeded, tmp_path, TS_UNDO, MEMBER_ID, actionId=by_member)
    assert undone["status"] == "undone"
    assert WATER_1 in water_ids(seeded)


async def test_an_action_typescript_records_reads_and_undoes_the_same_in_the_api(
    seeded: RealDb, tmp_path: Path
) -> None:
    action_id = ts(seeded, tmp_path, TS_DELETE, MEMBER_ID, waterId=WATER_1)
    assert WATER_1 not in water_ids(seeded)
    listed = (await call(seeded, MEMBER_ID, "GET", ACTIONS)).json()["actions"]
    from_ts = ts(seeded, tmp_path, TS_LIST, OWNER_ID)
    assert [a["id"] for a in listed] == [action_id]
    assert {k: v for k, v in listed[0].items() if k != "may_undo"} == from_ts[0]
    done = await call(seeded, MEMBER_ID, "POST", f"{ACTIONS}/{action_id}/undo")
    assert done.status_code == 200
    assert WATER_1 in water_ids(seeded)
