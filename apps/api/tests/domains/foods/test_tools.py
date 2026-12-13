"""The foods tools on the real schema: who may call them, the guarded merge and
remove-usual (capture, refusal, undo), the merge's repointing, the OFF quality
columns and Open Food Facts served only from the fixtures."""

from typing import Any

import httpx
import pytest

from foodable_api.core import food_source, recipe_follow
from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.guard import undo_agent_action
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OTHER_HOUSEHOLD_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
)
from tests.domains.foods.conftest import (
    COLA,
    EGGS,
    ELSEWHERE,
    KIRKLAND,
    LARGE_EGGS,
    MILK,
    call_tool,
    text,
)
from tests.support import off_fixtures
from tests.support.off_fixtures import NetworkOffError

BOT = HouseholdActor(HOUSEHOLD_ID)
OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
ADMIN = UserActor(ADMIN_ID, HOUSEHOLD_ID)
MEMBER = UserActor(MEMBER_ID, HOUSEHOLD_ID)
LONER = UserActor(LONER_ID, None)
OTHER = UserActor(OTHER_OWNER_ID, OTHER_HOUSEHOLD_ID)
STORE = "00000000-0000-4000-8000-0e0000000001"
SECTION = "00000000-0000-4000-8000-0e0000000002"

EVERYONE = pytest.mark.parametrize(
    "actor",
    [BOT, OWNER, ADMIN, MEMBER],
    ids=["household-token", "owner", "admin", "member"],
)


def _food(real: RealDb, food_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select name, archived_at is not null, generic_food_id::text, "
        "usual_product_id::text, usual_added_at is not null "
        "from public.foods where id = %s",
        (food_id,),
    )[0]


# ---- who may call them


@EVERYONE
async def test_every_member_and_the_household_token_read_the_catalog(
    seeded: RealDb, actor: UserActor | HouseholdActor
) -> None:
    found = await call_tool(actor, "get_food", {"food_id": EGGS})
    assert found.get("isError") is not True, text(found)
    assert found["structuredContent"]["name"] == "Eggs"
    usuals = await call_tool(actor, "list_usuals", {})
    assert [u["name"] for u in usuals["structuredContent"]["usuals"]] == ["Eggs"]


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("get_food", {"food_id": EGGS}),
        ("search_food", {"query": "eggs"}),
        ("list_usuals", {}),
        ("merge_foods", {"keep_id": EGGS, "drop_id": LARGE_EGGS}),
        ("remove_usual", {"food_id": EGGS}),
        ("rate_product", {"food_id": EGGS}),
    ],
)
async def test_a_person_with_no_household_is_refused(
    seeded: RealDb, tool: str, args: dict[str, Any]
) -> None:
    result = await call_tool(LONER, tool, args)
    assert result["isError"] is True
    assert text(result) == "Error: not a household member"
    assert _food(seeded, LARGE_EGGS)[1] is False


async def test_another_household_sees_none_of_this_one_s_foods(seeded: RealDb) -> None:
    found = await call_tool(OTHER, "get_food", {"food_id": EGGS})
    assert text(found) == "Error: Unknown food."
    merged = await call_tool(
        OTHER, "merge_foods", {"keep_id": ELSEWHERE, "drop_id": EGGS}
    )
    assert merged["isError"] is True
    assert _food(seeded, EGGS)[1] is False
    own = await call_tool(OTHER, "get_food", {"food_id": ELSEWHERE})
    assert own["structuredContent"]["name"] == "Rice"
    rated = await call_tool(OTHER, "rate_product", {"food_id": EGGS})
    assert rated["structuredContent"]["found"] is False


async def test_rate_product_checks_only_members_of_the_caller_s_household(
    seeded: RealDb,
) -> None:
    result = await call_tool(
        OWNER, "rate_product", {"food_id": EGGS, "user_id": OTHER_OWNER_ID}
    )
    assert result["isError"] is True
    everyone = await call_tool(OWNER, "rate_product", {"food_id": EGGS})
    assert [c["name"] for c in everyone["structuredContent"]["checks"]] == [
        "Ada",
        "Max",
        "Olive",
    ]
    # The household token names whom it asks for, and checks only them.
    one = await call_tool(BOT, "rate_product", {"food_id": EGGS, "user_id": MEMBER_ID})
    assert [c["name"] for c in one["structuredContent"]["checks"]] == ["Max"]


# ---- the guarded tools: capture, refusal, undo


async def test_merge_foods_is_refused_with_the_person_s_switch_off(
    seeded: RealDb,
) -> None:
    seeded.execute(
        "update public.household_members set agents_can_delete = false "
        "where user_id = %s",
        (MEMBER_ID,),
    )
    result = await call_tool(
        MEMBER, "merge_foods", {"keep_id": EGGS, "drop_id": LARGE_EGGS}
    )
    assert "Your agents can delete is Off" in text(result)
    assert _food(seeded, LARGE_EGGS)[1] is False
    assert seeded.scalar("select count(*) from public.agent_actions") == 0


async def test_a_merge_is_recorded_and_its_undo_puts_every_row_back(
    seeded: RealDb,
) -> None:
    seeded.execute("update public.household_members set agents_can_delete = true")
    seeded.execute(
        "insert into public.food_barcodes (household_id, barcode, food_id) "
        "values (%s, '12345678', %s)",
        (HOUSEHOLD_ID, LARGE_EGGS),
    )
    seeded.execute(
        "insert into public.grocery_stores (id, household_id, name) "
        "values (%s, %s, 'Main')",
        (STORE, HOUSEHOLD_ID),
    )
    seeded.execute(
        "insert into public.grocery_sections (id, household_id, store_id, name) "
        "values (%s, %s, %s, 'Dairy')",
        (SECTION, HOUSEHOLD_ID, STORE),
    )
    seeded.execute(
        "insert into public.grocery_lines (household_id, store_id, section_id, kind, "
        "display_name, amount, unit, food_id) "
        "values (%s, %s, %s, 'food', 'Large eggs', 12, 'each', %s)",
        (HOUSEHOLD_ID, STORE, SECTION, LARGE_EGGS),
    )
    before = seeded.rows(
        "select to_jsonb(t) - 'updated_at' from public.foods t order by id"
    )
    result = await call_tool(
        OWNER, "merge_foods", {"keep_id": EGGS, "drop_id": LARGE_EGGS}
    )
    assert result.get("isError") is not True, text(result)
    assert _food(seeded, LARGE_EGGS)[1] is True
    assert (
        seeded.scalar(
            "select food_id::text from public.food_barcodes where barcode = '12345678'"
        )
        == EGGS
    )
    assert seeded.scalar("select food_id::text from public.grocery_lines") == EGGS
    action = seeded.scalar(
        "select id::text from public.agent_actions where tool = 'merge_foods'"
    )
    undone = await undo_agent_action(HOUSEHOLD_ID, OWNER_ID, str(action))
    assert undone.status == "undone"
    assert seeded.scalar("select food_id::text from public.grocery_lines") == LARGE_EGGS
    assert (
        seeded.scalar(
            "select food_id::text from public.food_barcodes where barcode = '12345678'"
        )
        == LARGE_EGGS
    )
    after = seeded.rows(
        "select to_jsonb(t) - 'updated_at' from public.foods t order by id"
    )
    assert after == before


async def test_remove_usual_is_recorded_and_undone(seeded: RealDb) -> None:
    seeded.execute("update public.household_members set agents_can_delete = true")
    result = await call_tool(ADMIN, "remove_usual", {"food_id": EGGS})
    assert text(result).startswith("Removed Eggs from the Usuals list")
    # The product comes off the list (unlinked, never deleted) and the usual clears.
    assert _food(seeded, KIRKLAND)[1:3] == (False, None)
    assert _food(seeded, EGGS)[3] is None
    action = seeded.scalar(
        "select id::text from public.agent_actions where tool = 'remove_usual'"
    )
    undone = await undo_agent_action(HOUSEHOLD_ID, ADMIN_ID, str(action))
    assert undone.status == "undone"
    assert _food(seeded, KIRKLAND)[2] == EGGS
    assert _food(seeded, EGGS)[3] == KIRKLAND


async def test_remove_usual_is_refused_with_the_household_switch_off(
    seeded: RealDb,
) -> None:
    seeded.execute(
        "update public.households set household_preferences = "
        "household_preferences || '{\"agents.destructive_allowed\": false}'::jsonb"
    )
    result = await call_tool(OWNER, "remove_usual", {"food_id": EGGS})
    assert "Off" in text(result)
    assert _food(seeded, KIRKLAND)[2] == EGGS


# ---- the merge repoints every reference


async def test_a_merge_moves_aliases_and_the_dropped_name_onto_the_kept_food(
    seeded: RealDb,
) -> None:
    seeded.execute("update public.household_members set agents_can_delete = true")
    seeded.execute(
        "insert into public.food_aliases (household_id, food_id, alias) "
        "values (%s, %s, 'jumbo eggs')",
        (HOUSEHOLD_ID, LARGE_EGGS),
    )
    await call_tool(OWNER, "merge_foods", {"keep_id": EGGS, "drop_id": LARGE_EGGS})
    aliases = {
        a
        for (a,) in seeded.rows(
            "select alias from public.food_aliases where food_id = %s", (EGGS,)
        )
    }
    assert {"jumbo eggs", "large eggs"} <= aliases


# ---- OFF quality: written only by set_food_quality, [] apart from null


async def test_a_lookup_stores_the_quality_columns_with_empty_lists_kept(
    seeded: RealDb,
) -> None:
    seeded.execute(
        "insert into public.food_barcodes (household_id, barcode, food_id) "
        "values (%s, %s, %s)",
        (HOUSEHOLD_ID, COLA, MILK),
    )
    result = await call_tool(OWNER, "lookup_barcode", {"barcode": COLA})
    assert text(result).startswith("Sparkling Cola (Parity Beverages)")
    stored = seeded.rows(
        "select nutriscore_grade, additives_tags, allergens_tags, traces_tags "
        "from public.foods where id = %s",
        (MILK,),
    )[0]
    assert stored[0] is not None
    # OFF lists no allergens for the fixture: an empty list, never null.
    assert stored[2] == []


# ---- Open Food Facts: never called; the fixtures answer


async def test_lookups_are_served_by_the_fixture_transport_only(seeded: RealDb) -> None:
    source = food_source.current()
    assert isinstance(source, food_source.OffFoodSource)
    assert isinstance(source.transport, httpx.MockTransport)
    off_fixtures.requests.clear()
    await call_tool(OWNER, "lookup_barcode", {"barcode": COLA})
    await call_tool(OWNER, "search_food", {"query": "cola"})
    assert {r.url.host for r in off_fixtures.requests} == {off_fixtures.OFF_HOST}
    async with httpx.AsyncClient(transport=source.transport) as client:
        with pytest.raises(NetworkOffError):
            await client.get("https://example.com/")


async def test_an_answer_with_an_infinite_number_fails_the_output_check_in_sdk_words(
    seeded: RealDb,
) -> None:
    """convert_quantity builds its own result: an amount that converts to infinity
    is refused as the SDK's output check refuses it, not with FastMCP's words."""
    for args in (
        {"amount": 1e306, "unit": "kg", "to_unit": "g"},
        {"amount": 1e306, "unit": "kg", "to_unit": "g", "food_id": EGGS},
    ):
        answer = await call_tool(OWNER, "convert_quantity", args)
        assert answer.get("isError") is True
        assert text(answer) == (
            "Output validation error: Invalid structured content for tool "
            "convert_quantity: amount: Invalid input: expected number, received "
            "Infinity"
        )


async def test_the_foods_tools_tell_the_recipes_which_foods_changed(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    told: list[list[str]] = []

    async def noted(_actor: object, _household: str, ids: Any) -> None:
        told.append(sorted(i for i in ids if i))

    monkeypatch.setattr(recipe_follow, "after_food_write", noted)
    seeded.execute("update public.household_members set agents_can_delete = true")

    async def tool(actor: Any, name: str, args: dict[str, Any]) -> list[list[str]]:
        result = await call_tool(actor, name, args)
        assert result.get("isError") is not True, text(result)
        sent, told[:] = list(told), []
        return sent

    # A rename changes nothing a recipe makes; nutrition does.
    assert await tool(OWNER, "upsert_food", {"food_id": EGGS, "name": "Hen eggs"}) == []
    nutrition = await tool(OWNER, "upsert_food", {"food_id": EGGS, "calories": 150})
    assert nutrition == [[EGGS]]
    made = await call_tool(
        OWNER,
        "upsert_food",
        {"name": "Farm eggs", "generic_food_id": EGGS, "calories": 140},
    )
    assert made.get("isError") is not True, text(made)
    assert [len(ids) for ids in told] == [1]
    assert told[0][0] not in (EGGS, KIRKLAND, LARGE_EGGS, MILK)
    told.clear()
    unlinked = await tool(
        OWNER, "link_product", {"product_food_id": KIRKLAND, "food_id": None}
    )
    assert unlinked == [sorted([EGGS, KIRKLAND])]
    usual = await tool(
        OWNER, "set_usual_product", {"food_id": EGGS, "product_food_id": KIRKLAND}
    )
    assert usual == [sorted([EGGS, KIRKLAND])]
    assert await tool(OWNER, "remove_usual", {"food_id": EGGS}) == [[EGGS]]
    merged = await tool(OWNER, "merge_foods", {"keep_id": EGGS, "drop_id": LARGE_EGGS})
    assert merged == [sorted([EGGS, LARGE_EGGS])]


async def test_a_refused_guarded_tool_tells_the_recipes_nothing(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    told: list[Any] = []

    async def noted(_actor: object, _household: str, ids: Any) -> None:
        told.append(ids)

    monkeypatch.setattr(recipe_follow, "after_food_write", noted)
    seeded.execute(
        "update public.household_members set agents_can_delete = false "
        "where user_id = %s",
        (MEMBER_ID,),
    )
    result = await call_tool(
        MEMBER, "merge_foods", {"keep_id": EGGS, "drop_id": LARGE_EGGS}
    )
    assert "Your agents can delete is Off" in text(result)
    refused = await call_tool(MEMBER, "remove_usual", {"food_id": EGGS})
    assert "Your agents can delete is Off" in text(refused)
    assert told == []
