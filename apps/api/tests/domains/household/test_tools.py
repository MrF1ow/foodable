"""The household tools for each bearer: the household's bot token, its owner, admin
and member, a person with no household, and another household's owner. The texts
are the TypeScript server's (``mcp/tools/household.ts``)."""

from typing import Any

import pytest

from foodable_api.core import person_removal
from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.domains.household import service
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OTHER_HOUSEHOLD_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
    seed_household,
)
from tests.domains.household.conftest import call_tool

BOT = HouseholdActor(HOUSEHOLD_ID)
OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
ADMIN = UserActor(ADMIN_ID, HOUSEHOLD_ID)
MEMBER = UserActor(MEMBER_ID, HOUSEHOLD_ID)
LONER = UserActor(LONER_ID, None)
OTHER = UserActor(OTHER_OWNER_ID, OTHER_HOUSEHOLD_ID)


@pytest.fixture
def seeded(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    person_removal.install(
        [person_removal.NamedRemoval("household", service.PERSON_REMOVAL)]
    )
    return real_db


def text(result: dict[str, Any]) -> str:
    return result["content"][0]["text"]


@pytest.mark.parametrize(
    "actor", [BOT, OWNER, ADMIN, MEMBER], ids=["bot", "owner", "admin", "member"]
)
async def test_every_member_and_the_bot_read_the_household(
    seeded: RealDb, actor: UserActor | HouseholdActor
) -> None:
    members = await call_tool(actor, "list_members", {})
    assert text(members) == (
        f"Ada (admin) [user_id: {ADMIN_ID}]\n"
        f"Max (member) [user_id: {MEMBER_ID}]\n"
        f"Olive (owner) [user_id: {OWNER_ID}]"
    )
    config = await call_tool(actor, "get_household_config", {})
    assert text(config).startswith("Home\nTimezone: UTC\nRestock: off\n")


async def test_another_household_s_owner_reads_only_their_own(seeded: RealDb) -> None:
    members = await call_tool(OTHER, "list_members", {})
    assert members["structuredContent"] == {
        "members": [
            {"user_id": OTHER_OWNER_ID, "display_name": "Otto", "role": "owner"}
        ]
    }
    config = await call_tool(OTHER, "update_household_config", {"name": "Mine"})
    assert config["structuredContent"]["name"] == "Mine"
    assert seeded.rows("select name from public.households where id = %s", (HOUSEHOLD_ID,)) == [("Home",)]  # fmt: skip


@pytest.mark.parametrize("tool", ["list_members", "get_household_config", "update_household_config"])  # fmt: skip
async def test_a_person_with_no_household_is_refused(seeded: RealDb, tool: str) -> None:
    result = await call_tool(
        LONER, tool, {"name": "Mine"} if tool.startswith("update") else {}
    )
    assert result["isError"] is True
    assert text(result) == "Error: not a household member"


@pytest.mark.parametrize(
    ("actor", "allowed"),
    [(BOT, True), (OWNER, True), (ADMIN, True), (MEMBER, False)],
    ids=["bot", "owner", "admin", "member"],
)
async def test_the_owner_an_admin_or_the_bot_change_the_config(
    seeded: RealDb, actor: UserActor | HouseholdActor, allowed: bool
) -> None:
    result = await call_tool(
        actor,
        "update_household_config",
        {
            "name": "Den",
            "restock_enabled": True,
            "restock_weekday": 2,
            "restock_time": "09:15",
        },
    )
    if not allowed:
        assert (
            text(result) == "Error: only the household owner or an admin may call this"
        )
        assert seeded.rows("select name from public.households where id = %s", (HOUSEHOLD_ID,)) == [("Home",)]  # fmt: skip
        return
    assert text(result) == (
        "Updated Den. Timezone: UTC. Restock on (UTC). Plural names: kept as separate foods."
    )
    read = await call_tool(actor, "get_household_config", {})
    assert "Restock: on, Tuesday at 09:15 (UTC)" in text(read)


async def test_a_bad_change_is_refused_as_such_whoever_sends_it(seeded: RealDb) -> None:
    result = await call_tool(MEMBER, "update_household_config", {"name": "  "})
    assert text(result) == "Error: Enter a household name."


async def test_the_bot_cannot_delete_an_account(seeded: RealDb) -> None:
    result = await call_tool(BOT, "delete_account", {"confirm": True})
    assert result["isError"] is True
    assert text(result) == (
        "Error: Household tokens cannot delete accounts. Sign in as the user instead."
    )
    assert seeded.rows("select count(*) from public.users") == [(5,)]
    # TS records a confirmed call under the deleted-account id, which the insert
    # policy takes only from a person: the bot's row is refused and logged, as in TS.
    assert (
        seeded.rows(
            "select user_id from public.tool_analytics where tool_name = 'delete_account'"
        )
        == []
    )


def allow_agent_deletes(real: RealDb, user_id: str) -> None:
    real.execute(
        "update public.household_members set agents_can_delete = true "
        "where user_id = %s",
        (user_id,),
    )


@pytest.mark.parametrize("switch", ["person", "household"])
async def test_an_agent_cannot_delete_an_account_while_a_delete_switch_is_off(
    seeded: RealDb, switch: str
) -> None:
    seeded.execute(
        "insert into public.meals (id, user_id, description) values (%s, %s, 'Rice')",
        ("00000000-0000-4000-8000-00000000a001", MEMBER_ID),
    )
    if switch == "household":
        allow_agent_deletes(seeded, MEMBER_ID)
        seeded.execute(
            "update public.households set household_preferences = "
            "household_preferences || '{\"agents.destructive_allowed\": false}'::jsonb "
            "where id = %s",
            (HOUSEHOLD_ID,),
        )
    result = await call_tool(MEMBER, "delete_account", {"confirm": True})
    assert result["isError"] is True
    off = "Any agent can delete" if switch == "household" else "Your agents can delete"
    assert text(result).startswith(f"{off} is Off in Settings")
    assert "Nothing was changed." in text(result)
    assert seeded.rows("select count(*) from public.users where id = %s", (MEMBER_ID,)) == [(1,)]  # fmt: skip
    assert seeded.rows("select count(*) from public.household_members where user_id = %s", (MEMBER_ID,)) == [(1,)]  # fmt: skip
    assert seeded.rows("select count(*) from public.meals where user_id = %s", (MEMBER_ID,)) == [(1,)]  # fmt: skip


async def test_a_person_deletes_their_own_account_and_nobody_else_s(
    seeded: RealDb,
) -> None:
    allow_agent_deletes(seeded, MEMBER_ID)
    declined = await call_tool(MEMBER, "delete_account", {"confirm": False})
    assert text(declined) == "Account deletion cancelled. No data was removed."
    done = await call_tool(MEMBER, "delete_account", {"confirm": True})
    assert (
        text(done)
        == "Your account and all associated data have been permanently deleted."
    )
    assert seeded.rows("select count(*) from public.users where id = %s", (MEMBER_ID,)) == [(0,)]  # fmt: skip
    assert seeded.rows("select count(*) from public.users") == [(4,)]
    # The deletion took the person's earlier analytics with it, the declined call's
    # row among them; the confirmed call is recorded under the deleted-account id.
    assert seeded.rows(
        "select user_id from public.tool_analytics where tool_name = 'delete_account'"
    ) == [("[deleted]",)]
