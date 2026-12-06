"""The water service: its rows read back across the two servers, and the undo of a
delete the api records."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from foodable_api.core.actor import UserActor
from foodable_api.core.guard import ToolCaller
from foodable_api.domains.profile.service import js_iso
from foodable_api.domains.water import repository, service
from tests.core.conftest import (
    HOUSEHOLD_ID,
    OWNER_ID,
    RealDb,
    seed_household,
)
from tests.support.ts_server import run_ts, user_actor

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
AT = "2026-11-30T08:15:00.000Z"


@pytest.fixture
def seeded(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    return real_db


def ts(real: RealDb, tmp_path: Path, body: str, **input_: Any) -> Any:
    return run_ts(
        real.owner_url,
        real.app_url,
        tmp_path,
        body,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        **input_,
    )


# ---- across the two servers


async def test_an_entry_the_api_writes_reads_back_through_the_typescript_adapter(
    seeded: RealDb, tmp_path: Path
) -> None:
    logged = await service.insert_water(OWNER, OWNER_ID, 330, AT, "glass", None)
    got = ts(
        seeded,
        tmp_path,
        """
const { getWaterByDate } = await import(src + "/db/nutrition.ts");
return await getWaterByDate(input.userId, "2026-11-30", "UTC");
""",
        userId=OWNER_ID,
    )
    assert len(got) == 1
    row = got[0]
    assert (row["id"], row["amount_ml"], row["notes"]) == (
        logged.entry["id"],
        330,
        "glass",
    )
    assert row["idempotency_key"] == logged.entry["idempotency_key"]
    assert js_iso(service.profile.parse_instant(row["logged_at"])) == AT


async def test_an_entry_the_typescript_server_writes_reads_back_through_the_api(
    seeded: RealDb, tmp_path: Path
) -> None:
    written = ts(
        seeded,
        tmp_path,
        """
const { insertWater } = await import(src + "/db/nutrition.ts");
return (await insertWater(input.userId, { amount_ml: 500, logged_at: input.at, notes: "bottle" })).entry;
""",
        userId=OWNER_ID,
        at=AT,
    )
    rows = await service.entries_between(
        OWNER, OWNER_ID, "2026-11-30", "2026-11-30", "UTC"
    )
    assert [(str(r["id"]), r["amount_ml"], r["notes"]) for r in rows] == [
        (written["id"], 500, "bottle")
    ]
    # Both servers derive the same key from the same content: the api's write of
    # the same entry is the TypeScript one, deduplicated.
    again = await service.insert_water(OWNER, OWNER_ID, 500, AT, "bottle", None)
    assert again.deduplicated
    assert str(again.entry["id"]) == written["id"]


async def test_a_delete_the_api_records_is_undone_by_the_typescript_server(
    seeded: RealDb, tmp_path: Path
) -> None:
    seeded.execute("update public.household_members set agents_can_delete = true")
    logged = await service.insert_water(OWNER, OWNER_ID, 250, AT, None, None)
    entry_id = str(logged.entry["id"])
    before = seeded.rows(
        "select row_to_json(w) from public.water_log w where id = %s", (entry_id,)
    )
    await service.delete_water_as_agent(
        ToolCaller(OWNER, client="Claude"), OWNER_ID, entry_id
    )
    assert seeded.scalar("select count(*) from public.water_log") == 0
    action_id = str(
        seeded.scalar("select id from public.agent_actions where tool = 'delete_water'")
    )
    undone = ts(
        seeded,
        tmp_path,
        """
const { liveAgentActionDeps } = await import(src + "/db/agent-actions.ts");
const { undoAgentAction } = await import(src + "/domain/agent-actions.ts");
return await undoAgentAction(liveAgentActionDeps(), {
    householdId: input.householdId, userId: input.userId, actionId: input.actionId, now: new Date(),
});
""",
        householdId=HOUSEHOLD_ID,
        userId=OWNER_ID,
        actionId=action_id,
    )
    assert undone["status"] == "undone"
    assert (
        seeded.rows(
            "select row_to_json(w) from public.water_log w where id = %s", (entry_id,)
        )
        == before
    )


async def test_a_write_that_loses_the_idempotency_race_answers_with_the_winners_entry(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The unique index refuses the second insert; the service answers with the
    entry the concurrent write stored, as ``insertWater`` does."""
    first = await service.insert_water(OWNER, OWNER_ID, 330, AT, None, "k-1")
    real_by_key = repository.by_key
    contexts: list[str] = []

    async def miss_the_first_lookup(
        tx: Any, user_id: str, key: str, context: str = "look up water"
    ) -> Any:
        contexts.append(context)
        if context == "look up water":
            return None  # the concurrent write commits after this lookup
        return await real_by_key(tx, user_id, key, context)

    monkeypatch.setattr(repository, "by_key", miss_the_first_lookup)
    again = await service.insert_water(OWNER, OWNER_ID, 330, AT, None, "k-1")
    assert (again.entry["id"], again.deduplicated) == (first.entry["id"], True)
    assert contexts == ["look up water", "resolve idempotent water"]


async def test_two_concurrent_drinks_with_one_key_store_one_row_and_both_answer_it(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C268: a double submit (two tabs, a double click) with one idempotency key.
    Both requests miss each other's row on their first read and both insert; the
    unique index refuses the loser, which answers with the winner's entry, as
    ``insertWater`` did. One row, one created answer and one deduplicated."""
    real_by_key = repository.by_key
    both_looked = asyncio.Barrier(2)

    async def look_then_wait(
        tx: Any, user_id: str, key: str, context: str = "look up water"
    ) -> Any:
        found = await real_by_key(tx, user_id, key, context)
        if context == "look up water":
            await both_looked.wait()
        return found

    monkeypatch.setattr(repository, "by_key", look_then_wait)
    first, second = await asyncio.wait_for(
        asyncio.gather(
            service.insert_water(OWNER, OWNER_ID, 330, AT, None, "tap-1"),
            service.insert_water(OWNER, OWNER_ID, 330, AT, None, "tap-1"),
        ),
        timeout=30,
    )
    assert sorted([first.deduplicated, second.deduplicated]) == [False, True]
    assert first.entry["id"] == second.entry["id"]
    assert seeded.rows(
        "select amount_ml, idempotency_key from public.water_log where user_id = %s",
        (OWNER_ID,),
    ) == [(330, "tap-1")]
