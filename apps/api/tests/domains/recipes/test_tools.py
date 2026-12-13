"""The recipes tools an agent calls for the household's logs: ``log_recipe_for_people``
(any member of the household, in their own log) and ``cook_recipe`` logging for any
member it names, in the cook's own transaction; while ``log_meal`` and
``log_recipe_portion`` stay with the person the agent acts for."""

from typing import Any, cast

import pytest
from fastmcp import FastMCP

from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.guard import undo_agent_action
from foodable_api.core.mcp import RecordedTool, SentAsRecorded
from foodable_api.domains.foods import tools as foods_tools
from foodable_api.domains.nutrition import tools as nutrition_tools
from foodable_api.domains.recipes import tools
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
)
from tests.domains.household.conftest import _as  # pyright: ignore[reportPrivateUsage]
from tests.domains.kitchen.conftest import EGGS, MILK
from tests.domains.recipes.conftest import plan_day
from tests.domains.recipes.test_routes import (
    BASE_PORTION_KCAL,
    FARM_EGGS_KCAL,
    MEMBER_PORTION_KCAL,
    OFF_COLA,
    _cola_float,  # pyright: ignore[reportPrivateUsage]
    _cola_kcal,  # pyright: ignore[reportPrivateUsage]
    _eat,  # pyright: ignore[reportPrivateUsage]
    _eggs_line,  # pyright: ignore[reportPrivateUsage]
    _farm_eggs,  # pyright: ignore[reportPrivateUsage]
    _kcal,  # pyright: ignore[reportPrivateUsage]
    _meals,  # pyright: ignore[reportPrivateUsage]
    _members_version,  # pyright: ignore[reportPrivateUsage]
    _seed,  # pyright: ignore[reportPrivateUsage]
    _set_eggs,  # pyright: ignore[reportPrivateUsage]
    _stock,  # pyright: ignore[reportPrivateUsage]
    call,
    omelette,
)

BOT = HouseholdActor(HOUSEHOLD_ID)
OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
ADMIN = UserActor(ADMIN_ID, HOUSEHOLD_ID)
MEMBER = UserActor(MEMBER_ID, HOUSEHOLD_ID)


async def call_tool(
    actor: UserActor | HouseholdActor, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    mcp = FastMCP("recipes")
    tools.register(mcp)
    nutrition_tools.register(mcp)
    foods_tools.register(mcp)
    found = await mcp.get_tool(name)
    assert isinstance(found, RecordedTool)
    with _as(actor):
        answered = await found.run(arguments)
    return (
        cast("SentAsRecorded", answered)
        .to_mcp_result()
        .model_dump(mode="json", by_alias=True, exclude_none=True)
    )


def text(result: dict[str, Any]) -> str:
    return str(result["content"][0]["text"])


def failed(result: dict[str, Any]) -> bool:
    return result.get("isError") is True


async def _recipe(real: RealDb) -> str:
    _seed(real)
    return (await omelette(real))["id"]


async def test_log_recipe_for_people_logs_each_named_member_their_own_meal(
    kitchen: RealDb,
) -> None:
    rid = await _recipe(kitchen)
    await _members_version(kitchen, rid)
    result = await call_tool(
        MEMBER,
        "log_recipe_for_people",
        {
            "recipe_id": rid,
            "date": plan_day(1),
            "meal_type": "dinner",
            "member_ids": [OWNER_ID, MEMBER_ID],
            "portions": 1,
        },
    )
    assert not failed(result), text(result)
    structured = result["structuredContent"]
    assert len(structured["meal_ids"]) == 2
    assert structured["log_batch_id"] is None
    assert [(m[0], m[2]) for m in _meals(kitchen)] == [
        (OWNER_ID, BASE_PORTION_KCAL),
        (MEMBER_ID, MEMBER_PORTION_KCAL),
    ]
    assert "2 people" in text(result)


async def test_without_member_ids_it_logs_everyone_at_their_saved_portions(
    kitchen: RealDb,
) -> None:
    rid = await _recipe(kitchen)
    saved = await call(
        kitchen, MEMBER_ID, "PUT", f"/recipes/{rid}/portions/me", {"portion_count": 2}
    )
    assert saved.status_code == 200, saved.text
    result = await call_tool(
        BOT,
        "log_recipe_for_people",
        {
            "recipe_id": rid,
            "date": plan_day(1),
            "through": plan_day(2),
            "meal_type": "lunch",
        },
    )
    assert not failed(result), text(result)
    assert len(result["structuredContent"]["meal_ids"]) == 6
    assert result["structuredContent"]["log_batch_id"] is not None
    by_person = {m[0]: m[2] for m in _meals(kitchen) if m[3].startswith(plan_day(1))}
    assert by_person == {
        OWNER_ID: BASE_PORTION_KCAL,
        ADMIN_ID: BASE_PORTION_KCAL,
        MEMBER_ID: 2 * BASE_PORTION_KCAL,
    }


async def test_an_idempotency_key_makes_a_repeat_write_nothing_more(
    kitchen: RealDb,
) -> None:
    rid = await _recipe(kitchen)
    args = {
        "recipe_id": rid,
        "date": plan_day(1),
        "meal_type": "dinner",
        "member_ids": [OWNER_ID],
        "idempotency_key": "agent-key-1",
    }
    first = await call_tool(OWNER, "log_recipe_for_people", args)
    second = await call_tool(OWNER, "log_recipe_for_people", args)
    assert (
        first["structuredContent"]["meal_ids"]
        == second["structuredContent"]["meal_ids"]
    )
    assert "already logged" in text(second)
    assert kitchen.scalar("select count(*) from public.meals") == 1


@pytest.mark.parametrize(
    ("what", "change"),
    [
        ("an empty list", {"member_ids": []}),
        ("a repeated member", {"member_ids": [OWNER_ID, OWNER_ID.upper()]}),
        ("an outsider", {"member_ids": [OTHER_OWNER_ID]}),
        ("a user with no household", {"member_ids": [LONER_ID]}),
        ("an id that is no uuid", {"member_ids": ["everyone"]}),
        ("portions of zero", {"portions": 0}),
        ("portions of a thousand", {"portions": 1000}),
        ("a made-up meal", {"meal_type": "brunch"}),
        ("a date with a time", {"date": "2026-12-14 08:00"}),
        ("a date in words", {"date": "next tuesday"}),
        ("a range over 62 days", {"through": "2027-06-01"}),
        ("a day past a year", {"date": "2028-01-01"}),
        ("a recipe that is no uuid", {"recipe_id": "omelette"}),
        ("a recipe nobody has", {"recipe_id": "00000000-0000-4000-8000-0000000000ff"}),
    ],
)
async def test_log_recipe_for_people_refuses_what_it_cannot_place(
    kitchen: RealDb, what: str, change: dict[str, Any]
) -> None:
    rid = await _recipe(kitchen)
    args: dict[str, Any] = {
        "recipe_id": rid,
        "date": plan_day(1),
        "meal_type": "dinner",
        "member_ids": [OWNER_ID],
        **change,
    }
    result = await call_tool(OWNER, "log_recipe_for_people", args)
    assert failed(result), (what, text(result))
    assert kitchen.scalar("select count(*) from public.meals") == 0


@pytest.mark.parametrize(
    ("what", "change", "message"),
    [
        ("a recipe that is no uuid", {"recipe_id": "not-a-uuid"}, "Unknown recipe."),
        (
            "a recipe that is no uuid, for everyone",
            {"recipe_id": "not-a-uuid", "member_ids": None},
            "Unknown recipe.",
        ),
        (
            "a recipe nobody has",
            {"recipe_id": "00000000-0000-4000-8000-0000000000ff"},
            "Unknown recipe.",
        ),
        (
            "a member that is no uuid",
            {"member_ids": ["nope"]},
            "member_ids must be ids from list_members.",
        ),
        (
            "a member that is no uuid beside a real one",
            {"member_ids": [OWNER_ID, "nope"]},
            "member_ids must be ids from list_members.",
        ),
    ],
)
async def test_log_recipe_for_people_answers_a_bad_id_in_words_not_a_database_error(
    kitchen: RealDb, what: str, change: dict[str, Any], message: str
) -> None:
    rid = await _recipe(kitchen)
    args: dict[str, Any] = {
        "recipe_id": rid,
        "date": plan_day(1),
        "meal_type": "dinner",
        "member_ids": [OWNER_ID],
        **change,
    }
    if args["member_ids"] is None:
        del args["member_ids"]
    result = await call_tool(OWNER, "log_recipe_for_people", args)
    assert failed(result), what
    assert text(result) == f"Error: {message}", what
    assert kitchen.scalar("select count(*) from public.meals") == 0


async def test_a_draft_recipe_is_refused(kitchen: RealDb) -> None:
    rid = await _recipe(kitchen)
    kitchen.execute(
        "update public.recipes set verification = 'unverified', "
        "draft_expires_at = now() + interval '3 days' where id = %s",
        (rid,),
    )
    result = await call_tool(
        OWNER,
        "log_recipe_for_people",
        {"recipe_id": rid, "date": plan_day(1), "meal_type": "dinner"},
    )
    assert failed(result)
    assert "draft" in text(result)
    assert kitchen.scalar("select count(*) from public.meals") == 0


async def test_log_meal_and_log_recipe_portion_still_stay_with_the_acting_person(
    kitchen: RealDb,
) -> None:
    """Only a recipe log reaches another member's log: the hand logs stay at
    the person the agent acts for."""
    rid = await _recipe(kitchen)
    other_meal = await call_tool(
        MEMBER,
        "log_meal",
        {
            "meal_type": "dinner",
            "description": "Soup",
            "calories": 300,
            "target_member": OWNER_ID,
        },
    )
    assert failed(other_meal), text(other_meal)
    other_portion = await call_tool(
        MEMBER,
        "log_recipe_portion",
        {"recipe_id": rid, "portions": 1, "target_member": OWNER_ID},
    )
    assert failed(other_portion), text(other_portion)
    on_token = await call_tool(
        BOT,
        "log_recipe_portion",
        {"recipe_id": rid, "portions": 1, "user_id": MEMBER_ID},
    )
    assert failed(on_token), text(on_token)
    assert kitchen.scalar("select count(*) from public.meals") == 0


async def test_cook_recipe_logs_for_any_member_it_names_in_the_cooks_transaction(
    kitchen: RealDb,
) -> None:
    rid = await _recipe(kitchen)
    await _stock(kitchen, EGGS, 10, "each")
    await _stock(kitchen, MILK, 1000, "ml")
    result = await call_tool(
        MEMBER,
        "cook_recipe",
        {
            "recipe_id": rid,
            "portions_by_member": [
                {"user_id": OWNER_ID, "portions": 1},
                {"user_id": MEMBER_ID, "portions": 1},
            ],
            "meal_type": "dinner",
        },
    )
    assert not failed(result), text(result)
    assert len(result["structuredContent"]["meal_ids"]) == 2
    assert sorted(m[0] for m in _meals(kitchen)) == [OWNER_ID, MEMBER_ID]
    assert kitchen.rows(
        "select food_id::text, amount::float8 from public.fridge_items order by 1"
    ) == [(EGGS, 6.0), (MILK, 900.0)]
    outsider = await call_tool(
        MEMBER,
        "cook_recipe",
        {
            "recipe_id": rid,
            "portions_by_member": [{"user_id": OTHER_OWNER_ID, "portions": 1}],
        },
    )
    assert failed(outsider), text(outsider)
    assert kitchen.scalar("select count(*) from public.meals") == 2


# ----------------------------------------------------------------------
# Undo in Settings > AI connections
#
# An undo puts rows back that change what a recipe makes (the usual product it reads
# through, the food a merge folded away, a person's version, a line): the recipe's
# meals dated today or later follow, as they follow the write that was undone.
# ----------------------------------------------------------------------

ADMIN_FOOD_SWITCH = "update public.household_members set agents_can_delete = true"


def _action(real: RealDb, tool: str) -> str:
    return str(
        real.scalar(
            "select id::text from public.agent_actions where tool = %s", (tool,)
        )
    )


async def test_undoing_remove_usual_moves_a_future_recipe_meal_back(
    kitchen: RealDb,
) -> None:
    _seed(kitchen)
    kitchen.execute(ADMIN_FOOD_SWITCH)
    rid = (await omelette(kitchen))["id"]
    await _eat(kitchen, OWNER_ID, rid, plan_day(-1))
    await _eat(kitchen, OWNER_ID, rid, plan_day(1))
    await _farm_eggs(kitchen)
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL, FARM_EGGS_KCAL]
    removed = await call_tool(OWNER, "remove_usual", {"food_id": EGGS})
    assert not failed(removed), text(removed)
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL, BASE_PORTION_KCAL]
    undone = await undo_agent_action(
        HOUSEHOLD_ID, OWNER_ID, _action(kitchen, "remove_usual")
    )
    assert undone.status == "undone", undone.message
    # Tomorrow's meal reads through the usual product again; yesterday's stays.
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL, FARM_EGGS_KCAL]


async def test_undoing_a_merge_moves_a_future_recipe_meal_back(
    kitchen: RealDb,
) -> None:
    _seed(kitchen)
    kitchen.execute(ADMIN_FOOD_SWITCH)
    dup = "00000000-0000-4000-8000-0a0000000a01"
    kitchen.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, grams_per_each, calories, protein_g, carbs_g, fat_g) values "
        "(%s, %s, 'food', 'Large eggs', 'large eggs', 'each', 50, 200, 12, 1, 10)",
        (dup, HOUSEHOLD_ID),
    )
    rid = (
        await call(
            kitchen,
            OWNER_ID,
            "POST",
            "/recipes",
            {"name": "Scramble", "yield_portions": 2},
        )
    ).json()["id"]
    line = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"/recipes/{rid}/ingredients",
        {"food_id": dup, "amount": 4, "unit": "each"},
    )
    assert line.status_code == 201, line.text
    await _eat(kitchen, OWNER_ID, rid, plan_day(-1))
    await _eat(kitchen, OWNER_ID, rid, plan_day(1))
    assert _kcal(kitchen, OWNER_ID) == [200, 200]
    merged = await call_tool(OWNER, "merge_foods", {"keep_id": EGGS, "drop_id": dup})
    assert not failed(merged), text(merged)
    # The recipe's line is on Eggs now (140 per 100 g): two eggs, 100 g.
    assert _kcal(kitchen, OWNER_ID) == [200, 140]
    undone = await undo_agent_action(
        HOUSEHOLD_ID, OWNER_ID, _action(kitchen, "merge_foods")
    )
    assert undone.status == "undone", undone.message
    assert _kcal(kitchen, OWNER_ID) == [200, 200]


async def test_undoing_clear_recipe_variant_moves_that_persons_future_meal_back(
    kitchen: RealDb,
) -> None:
    _seed(kitchen)
    kitchen.execute(ADMIN_FOOD_SWITCH)
    rid = (await omelette(kitchen))["id"]
    await _members_version(kitchen, rid)
    await _eat(kitchen, MEMBER_ID, rid, plan_day(-1))
    await _eat(kitchen, MEMBER_ID, rid, plan_day(1))
    assert _kcal(kitchen, MEMBER_ID) == [MEMBER_PORTION_KCAL, MEMBER_PORTION_KCAL]
    cleared = await call_tool(
        MEMBER, "clear_recipe_variant", {"recipe_id": rid, "member_id": MEMBER_ID}
    )
    assert not failed(cleared), text(cleared)
    assert _kcal(kitchen, MEMBER_ID) == [MEMBER_PORTION_KCAL, BASE_PORTION_KCAL]
    undone = await undo_agent_action(
        HOUSEHOLD_ID, MEMBER_ID, _action(kitchen, "clear_recipe_variant")
    )
    assert undone.status == "undone", undone.message
    assert _kcal(kitchen, MEMBER_ID) == [MEMBER_PORTION_KCAL, MEMBER_PORTION_KCAL]


async def test_undoing_remove_recipe_ingredient_moves_a_future_recipe_meal_back(
    kitchen: RealDb,
) -> None:
    _seed(kitchen)
    kitchen.execute(ADMIN_FOOD_SWITCH)
    rid = (await omelette(kitchen))["id"]
    await _eat(kitchen, OWNER_ID, rid, plan_day(1))
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL]
    removed = await call_tool(
        OWNER,
        "remove_recipe_ingredient",
        {"recipe_id": rid, "ingredient_id": _eggs_line(kitchen, rid)},
    )
    assert not failed(removed), text(removed)
    # Only the milk is left: 100 ml a portion at 60 per 100 ml.
    assert _kcal(kitchen, OWNER_ID) == [30]
    undone = await undo_agent_action(
        HOUSEHOLD_ID, OWNER_ID, _action(kitchen, "remove_recipe_ingredient")
    )
    assert undone.status == "undone", undone.message
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL]


async def test_undoing_delete_meal_of_a_future_recipe_meal_follows_a_recipe_edit_since(
    kitchen: RealDb,
) -> None:
    """The deleted meal comes back with the figures it was logged at; the recipe was
    edited since, so the meal (dated tomorrow) follows the recipe as it is now."""
    _seed(kitchen)
    kitchen.execute(ADMIN_FOOD_SWITCH)
    rid = (await omelette(kitchen))["id"]
    meal = await _eat(kitchen, OWNER_ID, rid, plan_day(1))
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL]
    deleted = await call_tool(OWNER, "delete_meal", {"id": meal})
    assert not failed(deleted), text(deleted)
    assert _kcal(kitchen, OWNER_ID) == []
    await _set_eggs(kitchen, rid, 6)  # a portion is 240 kcal now
    undone = await undo_agent_action(
        HOUSEHOLD_ID, OWNER_ID, _action(kitchen, "delete_meal")
    )
    assert undone.status == "undone", undone.message
    assert _kcal(kitchen, OWNER_ID) == [MEMBER_PORTION_KCAL]


async def test_filling_a_food_from_a_barcode_lookup_updates_a_future_recipe_meal(
    kitchen: RealDb,
) -> None:
    await _cola_float(kitchen, barcode_filed=True)
    assert _cola_kcal(kitchen) == [None, None]
    found = await call_tool(OWNER, "lookup_barcode", {"barcode": OFF_COLA})
    assert not failed(found), text(found)
    # Open Food Facts filled the nutrition (42 kcal per 100 g): tomorrow's meal
    # follows, yesterday's stays as it was logged.
    assert _cola_kcal(kitchen) == [None, 42]


async def test_filling_a_food_from_a_recipe_line_by_barcode_updates_another_recipes_meal(
    kitchen: RealDb,
) -> None:
    """The line's own recipe follows its edit; the food Open Food Facts fills also
    moves the future meals of the other recipes that read it."""
    await _cola_float(kitchen, barcode_filed=True)
    assert _cola_kcal(kitchen) == [None, None]
    soda = await call(
        kitchen, OWNER_ID, "POST", "/recipes", {"name": "Soda", "yield_portions": 1}
    )
    assert soda.status_code == 201, soda.text
    added = await call_tool(
        OWNER,
        "add_recipe_ingredient",
        {
            "recipe_id": soda.json()["id"],
            "barcode": OFF_COLA,
            "amount": 50,
            "unit": "g",
        },
    )
    assert not failed(added), text(added)
    assert _cola_kcal(kitchen) == [None, 42]
