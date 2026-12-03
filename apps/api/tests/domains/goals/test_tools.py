"""set_nutrition_goals: clearing what a person set goes through the guard."""

from foodable_api.core.actor import UserActor
from foodable_api.core.guard import undo_agent_action
from tests.core.conftest import HOUSEHOLD_ID, MEMBER_ID, OWNER_ID, RealDb
from tests.domains.nutrition.test_tools import call_tool, text

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
MEMBER = UserActor(MEMBER_ID, HOUSEHOLD_ID)


def _goals(real: RealDb, user_id: str) -> tuple[object, ...]:
    found = real.rows(
        "select daily_calories, daily_protein_g::float, goal_name "
        "from public.nutrition_goals where user_id = %s",
        (user_id,),
    )
    return found[0] if found else ()


async def test_setting_goals_then_clearing_one_is_recorded_and_undone(
    seeded: RealDb,
) -> None:
    seeded.execute("update public.household_members set agents_can_delete = true")
    first = await call_tool(
        OWNER,
        "set_nutrition_goals",
        {"daily_calories": 2300, "daily_protein_g": 160, "goal_name": "Bulk"},
    )
    assert text(first).startswith("Goals updated."), text(first)
    assert _goals(seeded, OWNER_ID) == (2300, 160.0, "Bulk")
    cleared = await call_tool(OWNER, "set_nutrition_goals", {"daily_protein_g": None})
    assert cleared.get("isError") is not True, text(cleared)
    assert _goals(seeded, OWNER_ID) == (2300, None, "Bulk")
    action = seeded.scalar(
        "select id::text from public.agent_actions where tool = 'set_nutrition_goals'"
    )
    undone = await undo_agent_action(HOUSEHOLD_ID, OWNER_ID, str(action))
    assert undone.status == "undone"
    assert _goals(seeded, OWNER_ID) == (2300, 160.0, "Bulk")


async def test_clearing_a_goal_is_refused_with_the_person_s_switch_off(
    seeded: RealDb,
) -> None:
    await call_tool(MEMBER, "set_nutrition_goals", {"daily_calories": 1800})
    seeded.execute(
        "update public.household_members set agents_can_delete = false "
        "where user_id = %s",
        (MEMBER_ID,),
    )
    refused = await call_tool(MEMBER, "set_nutrition_goals", {"daily_calories": None})
    assert "Off" in text(refused)
    assert _goals(seeded, MEMBER_ID)[0] == 1800
    assert seeded.scalar("select count(*) from public.agent_actions") == 0


def _goal_state(real: RealDb) -> list[tuple[object, ...]]:
    return real.rows(
        "select to_jsonb(g) - 'updated_at' from public.nutrition_goals g "
        "union all select to_jsonb(d) - 'updated_at' from public.nutrition_goal_days d "
        "order by 1"
    )


async def _with_overrides(real: RealDb) -> None:
    real.execute("update public.household_members set agents_can_delete = true")
    for args in (
        {"daily_calories": 2000, "daily_protein_g": 120, "goal_name": "Bulk"},
        {"from": "2026-12-01", "to": "2026-12-03", "daily_calories": 2500},
    ):
        done = await call_tool(OWNER, "set_nutrition_goals", args)
        assert done.get("isError") is not True, text(done)


async def test_half_change(seeded: RealDb) -> None:
    """clear: true with a defaults write the database refuses changes nothing and
    records nothing: the overrides' clear rolls back with it (one transaction)."""
    await _with_overrides(seeded)
    before = _goal_state(seeded)
    failed = await call_tool(
        OWNER, "set_nutrition_goals", {"clear": True, "daily_water_ml": 1e12}
    )
    assert failed.get("isError") is True, text(failed)
    assert "integer out of range" in text(failed)
    assert _goal_state(seeded) == before
    assert seeded.scalar("select count(*) from public.nutrition_goal_days") == 3
    assert seeded.scalar("select count(*) from public.agent_actions") == 0


async def test_clear_all_with_a_cleared_default_is_undone_in_full(
    seeded: RealDb,
) -> None:
    """clear: true plus a null target commits both parts together, each recorded
    as TS records it; undoing them puts every override and the target back."""
    await _with_overrides(seeded)
    before = _goal_state(seeded)
    done = await call_tool(
        OWNER, "set_nutrition_goals", {"clear": True, "daily_protein_g": None}
    )
    assert text(done).startswith("Cleared 3 per-day goal overrides on every day. "), (
        text(done)
    )
    assert seeded.scalar("select count(*) from public.nutrition_goal_days") == 0
    actions = [
        str(r[0])
        for r in seeded.rows(
            "select id::text from public.agent_actions order by created_at desc"
        )
    ]
    assert len(actions) == 2
    for action in actions:
        undone = await undo_agent_action(HOUSEHOLD_ID, OWNER_ID, action)
        assert undone.status == "undone", undone
    assert _goal_state(seeded) == before
