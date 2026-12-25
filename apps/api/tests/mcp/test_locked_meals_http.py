"""``/mcp`` over HTTP, in both protocol eras: while ``strict-macros`` is on a meal's
totals are its items' sum and a meal with no items is locked; with it off every call
is answered as it was. The household's real rows, a real flag row."""

import re
from typing import Any

import pytest
from starlette.requests import Request

from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.flags import FLAGS
from foodable_api.core.mcp import McpViewer
from foodable_api.domains.nutrition import service as nutrition
from foodable_api.domains.recipes import service as recipes
from foodable_api.main import create_app
from tests.core.conftest import HOUSEHOLD_ID, OWNER_ID, RealDb, served
from tests.domains.foods.conftest import set_strict_macros, table_state
from tests.domains.kitchen.conftest import EGGS, FRIDGE, MILK
from tests.domains.recipes.conftest import plan_day
from tests.mcp.test_http import _settings  # pyright: ignore[reportPrivateUsage]
from tests.support.mcp import ERAS, parse_body, rpc

LK_AT = "2026-11-30T12:00:00.000Z"
LK_TOTALS = "A meal's totals are the sum of its items. Change an item's amount instead."
LK_SHAPES = ["item meal", "quick log", "locked meal"]


def _lk_numbers(real: RealDb) -> None:
    """The kitchen's eggs and milk with all four macros, so each can be used while the
    flag is on."""
    real.execute(
        "update public.foods set calories = 143, protein_g = 12.6, carbs_g = 0.7, "
        "fat_g = 9.5 where id = %s",
        (EGGS,),
    )
    real.execute(
        "update public.foods set calories = 64, protein_g = 3.4, carbs_g = 4.8, "
        "fat_g = 3.6 where id = %s",
        (MILK,),
    )


async def _lk_household() -> str:
    return HOUSEHOLD_ID


async def _lk_meal(real: RealDb, shape: str) -> str:
    """A meal of ``shape`` written with the flag off, by id."""
    set_strict_macros(real, False)
    owner = UserActor(OWNER_ID, HOUSEHOLD_ID)
    if shape == "locked meal":
        await nutrition.insert_meal(
            owner,
            OWNER_ID,
            nutrition.MealWrite(
                description="Soup", meal_type="lunch", calories=300, logged_at=LK_AT
            ),
        )
    elif shape == "quick log":
        await nutrition.log_meal(
            owner,
            OWNER_ID,
            nutrition.MealWrite(
                description="Mum's lasagne",
                meal_type="dinner",
                calories=612,
                protein_g=31,
                carbs_g=60,
                fat_g=24,
                logged_at=LK_AT,
            ),
            None,
            _lk_household,
        )
    else:
        await nutrition.log_meal(
            owner,
            OWNER_ID,
            nutrition.MealWrite(description="Eggs", meal_type="lunch", logged_at=LK_AT),
            [nutrition.MealItemSpec(food_id=EGGS, amount=2, unit="each")],
            _lk_household,
        )
    return str(real.scalar("select id::text from public.meals order by logged_at, id"))


async def _lk_person(_: Request) -> McpViewer:
    return McpViewer(
        kind="user", widgets=True, goals=True, actor=UserActor(OWNER_ID, HOUSEHOLD_ID)
    )


async def _lk_call(client: Any, era: str, name: str, arguments: dict[str, Any]) -> Any:
    """The tool's result as it came, an error included."""
    answered = parse_body(
        await rpc(client, "tools/call", {"name": name, "arguments": arguments}, era=era)
    )
    assert "error" not in answered, answered
    return answered["result"]


def _lk_words(result: Any) -> str:
    return str(result["content"][0]["text"])


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize("strict", [False, True], ids=["flag off", "flag on"])
@pytest.mark.parametrize("shape", LK_SHAPES)
async def test_locked_http_update_meal_with_a_typed_total_as_the_flag_says(
    kitchen: RealDb, era: str, strict: bool, shape: str
) -> None:
    _lk_numbers(kitchen)
    meal_id = await _lk_meal(kitchen, shape)
    set_strict_macros(kitchen, strict)
    before = table_state(kitchen)
    async with served(
        create_app(_settings(kitchen), viewer_resolver=_lk_person), kitchen
    ) as client:
        result = await _lk_call(
            client, era, "update_meal", {"id": meal_id, "calories": 111}
        )
    if strict:
        assert result["isError"] is True
        assert _lk_words(result) == f"Error: {LK_TOTALS}"
        assert table_state(kitchen) == before
    else:
        assert result.get("isError") is not True, _lk_words(result)
        assert kitchen.scalar("select calories from public.meals") == 111


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize("strict", [False, True], ids=["flag off", "flag on"])
async def test_locked_http_a_meal_with_no_items_and_an_edit_that_would_empty_one(
    kitchen: RealDb, era: str, strict: bool
) -> None:
    _lk_numbers(kitchen)
    locked = await _lk_meal(kitchen, "locked meal")
    set_strict_macros(kitchen, False)
    await nutrition.log_meal(
        UserActor(OWNER_ID, HOUSEHOLD_ID),
        OWNER_ID,
        nutrition.MealWrite(description="Milk", meal_type="snack", logged_at=LK_AT),
        [nutrition.MealItemSpec(food_id=MILK, amount=200, unit="ml")],
        _lk_household,
    )
    held = str(
        kitchen.scalar("select id::text from public.meals where description = 'Milk'")
    )
    set_strict_macros(kitchen, strict)
    async with served(
        create_app(_settings(kitchen), viewer_resolver=_lk_person), kitchen
    ) as client:
        first = await _lk_call(
            client,
            era,
            "update_meal",
            {"id": locked, "items": [{"food_id": EGGS, "amount": 1, "unit": "each"}]},
        )
        emptied = await _lk_call(client, era, "update_meal", {"id": held, "items": []})
    if strict:
        assert first["isError"] is True
        assert _lk_words(first).startswith("Error: This meal has no items, so ")
        assert emptied["isError"] is True
        assert _lk_words(emptied) == (
            "Error: A meal needs at least one item; delete the meal instead"
        )
        assert kitchen.scalar("select count(*) from public.meal_items") == 1
    else:
        assert first.get("isError") is not True
        assert emptied.get("isError") is not True
        assert kitchen.scalar("select count(*) from public.meal_items") == 2


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize("strict", [False, True], ids=["flag off", "flag on"])
async def test_locked_http_log_meal_with_items_and_totals_as_the_flag_says(
    kitchen: RealDb, era: str, strict: bool
) -> None:
    _lk_numbers(kitchen)
    set_strict_macros(kitchen, strict)
    before = table_state(kitchen)
    args = {
        "meal_type": "lunch",
        "description": "Eggs",
        "items": [{"food_id": EGGS, "amount": 2, "unit": "each"}],
        "calories": 9999,
        "logged_at": LK_AT,
    }
    async with served(
        create_app(_settings(kitchen), viewer_resolver=_lk_person), kitchen
    ) as client:
        result = await _lk_call(client, era, "log_meal", args)
    if strict:
        assert result["isError"] is True
        assert _lk_words(result).startswith(
            "Error: A meal's totals are the sum of its items. Send the items without "
            "totals, or the totals without items."
        )
        assert table_state(kitchen) == before
    else:
        assert result.get("isError") is not True, _lk_words(result)
        assert "ignored" in _lk_words(result).lower()
        assert kitchen.scalar("select calories from public.meals") == 143


@pytest.mark.parametrize("era", ERAS)
async def test_locked_http_every_meal_a_recipe_or_the_fridge_logs_has_items(
    kitchen: RealDb, era: str
) -> None:
    """Recipe portions, a pre-logged recipe, cooking and eating from the fridge
    write items: with the flag on none of those meals is born locked."""
    _lk_numbers(kitchen)
    db = recipes.Db(UserActor(OWNER_ID, HOUSEHOLD_ID))
    made = await recipes.create_recipe(
        db,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        name="Omelette",
        yield_portions=2,
    )
    for food, amount, unit in ((EGGS, 4, "each"), (MILK, 100, "ml")):
        await recipes.add_ingredient_by_id(
            db, HOUSEHOLD_ID, made.id, food, amount=amount, unit=unit
        )
    set_strict_macros(kitchen, True)
    async with served(
        create_app(_settings(kitchen), viewer_resolver=_lk_person), kitchen
    ) as client:
        stocked = await _lk_call(
            client,
            era,
            "add_fridge_item",
            {"kind": "food", "location_id": FRIDGE, "food_id": EGGS, "amount": 20},
        )
        await _lk_call(
            client,
            era,
            "add_fridge_item",
            {"kind": "food", "location_id": FRIDGE, "food_id": MILK, "amount": 2000},
        )
        calls = [
            ("log_recipe_portion", {"recipe_id": made.id, "portions": 1}),
            (
                "log_recipe_for_people",
                {
                    "recipe_id": made.id,
                    "date": plan_day(1),
                    "meal_type": "dinner",
                    "member_ids": [OWNER_ID],
                    "portions": 1,
                },
            ),
            (
                "cook_recipe",
                {
                    "recipe_id": made.id,
                    "portions_by_member": [{"user_id": OWNER_ID, "portions": 1}],
                    "meal_type": "dinner",
                },
            ),
            (
                "eat_fridge_item",
                {"id": stocked["structuredContent"]["id"], "amount": 2},
            ),
        ]
        for name, args in calls:
            answered = await _lk_call(client, era, name, args)
            assert answered.get("isError") is not True, (name, _lk_words(answered))
    assert kitchen.scalar("select count(*) from public.meals") == 4
    assert (
        kitchen.scalar(
            "select count(*) from public.meals m where not exists "
            "(select 1 from public.meal_items i where i.meal_id = m.id)"
        )
        == 0
    )


# ---------------------------------------------------------------------------
# A JSON null over /mcp: it reads as 0 (``z.coerce``), and still counts as not sent
# while the flag is on

LK_NUTRIENTS = (
    "calories",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sugar_g",
    "alcohol_g",
    "caffeine_mg",
)
LK_NO_NUMBERS = "This log needs calories, protein, carbs and fat."


def _lk_columns(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select description, calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, "
        "alcohol_g, caffeine_mg from public.meals order by description"
    )


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize("shape", ["item meal", "locked meal"])
async def test_locked_http_a_null_nutrient_on_update_meal_is_not_sent_while_the_flag_is_on(
    kitchen: RealDb, era: str, shape: str
) -> None:
    _lk_numbers(kitchen)
    meal_id = await _lk_meal(kitchen, shape)
    set_strict_macros(kitchen, True)
    numbers = _lk_columns(kitchen)[0][1:]
    async with served(
        create_app(_settings(kitchen), viewer_resolver=_lk_person), kitchen
    ) as client:
        for n, field in enumerate(LK_NUTRIENTS):
            result = await _lk_call(
                client,
                era,
                "update_meal",
                {"id": meal_id, "description": f"Renamed {n}", field: None},
            )
            assert result.get("isError") is not True, (field, _lk_words(result))
            # The meal's words changed and its numbers did not move.
            row = _lk_columns(kitchen)[0]
            assert (row[0], row[1:]) == (f"Renamed {n}", numbers), field
        # Zero is a number: it is refused, next to a null that is not.
        zero = await _lk_call(
            client,
            era,
            "update_meal",
            {"id": meal_id, "calories": 0, "protein_g": None},
        )
        assert zero["isError"] is True
        assert _lk_words(zero) == f"Error: {LK_TOTALS}"
        # A null next to items changes nothing either: the items are the totals.
        swapped = await _lk_call(
            client,
            era,
            "update_meal",
            {"id": meal_id, "calories": None, "items": []},
        )
        assert (swapped.get("isError") is True) == (shape == "item meal")
        if shape == "item meal":
            assert _lk_words(swapped) == (
                "Error: A meal needs at least one item; delete the meal instead"
            )


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize("shape", ["item meal", "locked meal"])
async def test_locked_http_off_a_null_nutrient_on_update_meal_still_reads_as_zero(
    kitchen: RealDb, era: str, shape: str
) -> None:
    _lk_numbers(kitchen)
    meal_id = await _lk_meal(kitchen, shape)
    set_strict_macros(kitchen, False)
    async with served(
        create_app(_settings(kitchen), viewer_resolver=_lk_person), kitchen
    ) as client:
        for field in LK_NUTRIENTS:
            result = await _lk_call(
                client,
                era,
                "update_meal",
                {"id": meal_id, "description": "Renamed", field: None},
            )
            assert result.get("isError") is not True, (field, _lk_words(result))
            column = LK_NUTRIENTS.index(field) + 1
            assert _lk_columns(kitchen)[0][column] == 0, field


@pytest.mark.parametrize("era", ERAS)
async def test_locked_http_a_null_nutrient_next_to_items_on_log_meal_is_not_sent_while_the_flag_is_on(
    kitchen: RealDb, era: str
) -> None:
    _lk_numbers(kitchen)
    set_strict_macros(kitchen, True)
    async with served(
        create_app(_settings(kitchen), viewer_resolver=_lk_person), kitchen
    ) as client:
        for n, field in enumerate(LK_NUTRIENTS):
            result = await _lk_call(
                client,
                era,
                "log_meal",
                {
                    "meal_type": "lunch",
                    "description": f"Eggs {n}",
                    "items": [{"food_id": EGGS, "amount": 2, "unit": "each"}],
                    "logged_at": f"2026-11-{10 + n}T12:00:00.000Z",
                    field: None,
                },
            )
            assert result.get("isError") is not True, (field, _lk_words(result))
            # No warning that a number was ignored: none was sent.
            assert "ignored" not in _lk_words(result), field
        # Zero is a number and is refused next to items.
        zero = await _lk_call(
            client,
            era,
            "log_meal",
            {
                "meal_type": "lunch",
                "description": "Eggs zero",
                "items": [{"food_id": EGGS, "amount": 2, "unit": "each"}],
                "calories": 0,
                "protein_g": None,
            },
        )
        assert zero["isError"] is True
        assert _lk_words(zero).startswith(f"Error: {LK_BOTH}")
    assert kitchen.scalar("select count(*) from public.meals") == len(LK_NUTRIENTS)
    assert kitchen.scalar("select count(*) from public.meal_items") == len(LK_NUTRIENTS)


LK_BOTH = (
    "A meal's totals are the sum of its items. Send the items without totals, or "
    "the totals without items."
)


@pytest.mark.parametrize("era", ERAS)
async def test_locked_http_off_a_null_nutrient_next_to_items_on_log_meal_is_still_ignored(
    kitchen: RealDb, era: str
) -> None:
    _lk_numbers(kitchen)
    set_strict_macros(kitchen, False)
    async with served(
        create_app(_settings(kitchen), viewer_resolver=_lk_person), kitchen
    ) as client:
        for n, field in enumerate(LK_NUTRIENTS):
            result = await _lk_call(
                client,
                era,
                "log_meal",
                {
                    "meal_type": "lunch",
                    "description": f"Eggs {n}",
                    "items": [{"food_id": EGGS, "amount": 2, "unit": "each"}],
                    "logged_at": f"2026-11-{10 + n}T12:00:00.000Z",
                    field: None,
                },
            )
            assert result.get("isError") is not True, (field, _lk_words(result))
            # Read as a 0 that was sent, it is ignored with a warning, as it was.
            assert "ignored" in _lk_words(result), field
    assert kitchen.scalar("select count(*) from public.meal_items") == len(LK_NUTRIENTS)


@pytest.mark.parametrize("era", ERAS)
async def test_locked_http_a_log_of_a_description_and_nulls_is_a_log_with_no_numbers(
    kitchen: RealDb, era: str
) -> None:
    """With the flag on a null is no number, so a description with only nulls is
    refused as a description alone is; with it off the nulls are the 0 they were."""
    set_strict_macros(kitchen, True)
    before = table_state(kitchen)
    nulls: dict[str, Any] = dict.fromkeys(LK_NUTRIENTS)
    async with served(
        create_app(_settings(kitchen), viewer_resolver=_lk_person), kitchen
    ) as client:
        for field in LK_NUTRIENTS:
            result = await _lk_call(
                client,
                era,
                "log_meal",
                {
                    "meal_type": "snack",
                    "description": "Coffee",
                    "logged_at": LK_AT,
                    field: None,
                },
            )
            assert result["isError"] is True, field
            assert LK_NO_NUMBERS in _lk_words(result), field
        every = await _lk_call(
            client,
            era,
            "log_meal",
            {
                "meal_type": "snack",
                "description": "Coffee",
                "logged_at": LK_AT,
                **nulls,
            },
        )
        assert every["isError"] is True
        assert LK_NO_NUMBERS in _lk_words(every)
        assert table_state(kitchen) == before
        # A number typed next to a null is the one that was sent.
        set_strict_macros(kitchen, False)
        for field in LK_NUTRIENTS:
            written = await _lk_call(
                client,
                era,
                "log_meal",
                {
                    "meal_type": "snack",
                    "description": f"Coffee {field}",
                    "logged_at": LK_AT,
                    field: None,
                },
            )
            assert written.get("isError") is not True, (field, _lk_words(written))
    rows = _lk_columns(kitchen)
    assert len(rows) == len(LK_NUTRIENTS)
    for field in LK_NUTRIENTS:
        (row,) = [r for r in rows if r[0] == f"Coffee {field}"]
        assert row[1:][LK_NUTRIENTS.index(field)] == 0, field


async def _lk_household_viewer(_: Request) -> McpViewer:
    return McpViewer(
        kind="household",
        flags=frozenset(FLAGS),
        widgets=True,
        goals=True,
        actor=HouseholdActor(HOUSEHOLD_ID),
    )


async def _lk_listed_tool(client: Any, era: str, name: str) -> dict[str, Any]:
    listed = parse_body(await rpc(client, "tools/list", era=era))["result"]["tools"]
    (found,) = [t for t in listed if t["name"] == name]
    return found


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize("kind", ["household", "user"])
async def test_locked_http_update_meal_says_what_becomes_of_totals_sent_with_items(
    kitchen: RealDb, era: str, kind: str
) -> None:
    """The text is fixed when the server starts, so it has to be true with the flag on
    (refused) and off (ignored with a warning): in the words ``log_meal`` uses."""
    viewer = _lk_household_viewer if kind == "household" else _lk_person
    async with served(
        create_app(_settings(kitchen), viewer_resolver=viewer), kitchen
    ) as client:
        update = await _lk_listed_tool(client, era, "update_meal")
        log = await _lk_listed_tool(client, era, "log_meal")
    clause = (
        "totals sent with items are ignored with a warning, or refused if macros "
        "are required"
    )
    assert clause in log["inputSchema"]["properties"]["items"]["description"]
    assert clause in update["inputSchema"]["properties"]["items"]["description"]
    assert "any totals you send are ignored" not in str(update)
    # A field that is refused with the flag on does not tell an agent to pass it.
    for field in ("fiber_g", "sugar_g"):
        said = update["inputSchema"]["properties"][field]["description"]
        assert "pass it here" not in said, field
        assert "Every meal should carry one" in said, field


LK_LOG_MEAL_NUTRIENTS = ("fiber_g", "sugar_g", "caffeine_mg")
LK_NEXT_STEP = (
    " Ask the person for what is missing, then send the log again with all four "
    "macros: calories, protein_g, carbs_g and fat_g. If the household already has "
    "this food (search_food), log it with items instead: its food_id, an amount "
    "and a unit, and no totals."
)


def _lk_log_meal_texts(tool: dict[str, Any]) -> dict[str, str]:
    """Every text an agent reads of ``log_meal``: the tool's own under its name, and
    each argument's under the argument's."""
    properties = tool["inputSchema"]["properties"]
    return {
        **{name: p["description"] for name, p in properties.items()},
        "log_meal": tool["description"],
    }


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize("kind", ["household", "user"])
async def test_locked_http_no_log_meal_text_asks_for_totals_with_items(
    kitchen: RealDb, era: str, kind: str
) -> None:
    """With the flag on totals sent next to items are refused, and the texts are fixed
    when the server starts: none of them may order a nutrient on every meal or entry
    before it has said that is a meal without items, or an agent that obeys sends the
    nutrient with its items. They ask for fiber, sugar and caffeine on a meal logged
    without items, and say that with items the foods supply the numbers; what the
    texts taught about those nutrients is all still there."""
    viewer = _lk_household_viewer if kind == "household" else _lk_person
    async with served(
        create_app(_settings(kitchen), viewer_resolver=viewer), kitchen
    ) as client:
        texts = _lk_log_meal_texts(await _lk_listed_tool(client, era, "log_meal"))
    for name, said in texts.items():
        ordered = re.search(r"\bevery (meal|entry)\b", said, re.IGNORECASE)
        if ordered:
            assert "without items" in said[: ordered.start()], name
    said = texts["log_meal"]
    assert "With items the foods supply the numbers: send no totals." in said
    assert "On a meal without items, fiber, sugar and caffeine are only worth" in said
    assert "send them on EVERY such meal, as you send protein, carbs and fat" in said
    assert "decide it deliberately on every such entry" in said
    assert "Without items, putting '180 mg caffeine' or '6 g fiber' in notes" in said
    for field in LK_LOG_MEAL_NUTRIENTS:
        assert "without items" in texts[field], field
        assert "send no totals" in texts[field], field
    # The rest of what an agent is taught about them.
    assert "Work in this order: a nutrition label, a barcode lookup" in said
    assert "A 0 is the right answer wherever 0 is true" in said
    assert "OMIT the field rather than sending 0" in said
    assert "chia 34 g" in texts["fiber_g"]
    assert "send 0 there, do not omit the field" in texts["fiber_g"]
    assert "milk chocolate 52 g" in texts["sugar_g"]
    assert "send 0 there, do not omit the field" in texts["sugar_g"]
    assert "a missing value is not a zero" in texts["fiber_g"]
    assert "a missing value is not a zero" in texts["sugar_g"]
    omit_rule = "Omit the field for anything that is not a caffeine source"
    assert omit_rule in texts["caffeine_mg"]
    assert "a double espresso is 126 mg" in texts["caffeine_mg"]


LK_COFFEE = {
    "calories": 143,
    "protein_g": 12.6,
    "carbs_g": 0.7,
    "fat_g": 9.5,
    "fiber_g": 0,
    "sugar_g": 0.4,
    "caffeine_mg": 95,
}


@pytest.mark.parametrize("era", ERAS)
@pytest.mark.parametrize("strict", [False, True], ids=["flag off", "flag on"])
async def test_locked_http_an_agent_that_does_what_the_log_meal_texts_say_is_not_refused(
    kitchen: RealDb, era: str, strict: bool
) -> None:
    """An agent reads the texts and logs a meal twice: once from the household's foods
    and once from numbers. Next to items it sends the nutrients whose text does not
    limit them to a meal without items; without items it sends all it was asked for."""
    _lk_numbers(kitchen)
    set_strict_macros(kitchen, strict)
    async with served(
        create_app(_settings(kitchen), viewer_resolver=_lk_person), kitchen
    ) as client:
        texts = _lk_log_meal_texts(await _lk_listed_tool(client, era, "log_meal"))
        with_items = {
            f: LK_COFFEE[f]
            for f in LK_LOG_MEAL_NUTRIENTS
            if "without items" not in texts[f]
        }
        from_foods = await _lk_call(
            client,
            era,
            "log_meal",
            {
                "meal_type": "lunch",
                "description": "Eggs",
                "items": [{"food_id": EGGS, "amount": 2, "unit": "each"}],
                "logged_at": LK_AT,
                **with_items,
            },
        )
        assert from_foods.get("isError") is not True, _lk_words(from_foods)
        from_numbers = await _lk_call(
            client,
            era,
            "log_meal",
            {
                "meal_type": "snack",
                "description": "Coffee with milk",
                "logged_at": LK_AT,
                **LK_COFFEE,
            },
        )
        assert from_numbers.get("isError") is not True, _lk_words(from_numbers)
    rows = {r[0]: r[1:] for r in _lk_columns(kitchen)}
    assert rows["Eggs"][0] == 143
    stored = [None if v is None else float(v) for v in rows["Coffee with milk"]]
    assert stored == [143, 12.6, 0.7, 9.5, 0, 0.4, None, 95]


@pytest.mark.parametrize("era", ERAS)
async def test_locked_http_a_log_short_of_numbers_says_what_to_do_next(
    kitchen: RealDb, era: str
) -> None:
    """The household has Eggs with all four macros. A log called Eggs that lacks numbers
    is refused as the log, and the agent is told to give all four or to log the food as
    an item."""
    _lk_numbers(kitchen)
    set_strict_macros(kitchen, True)
    before = table_state(kitchen)
    async with served(
        create_app(_settings(kitchen), viewer_resolver=_lk_person), kitchen
    ) as client:
        for extra, said in (
            ({}, "This log needs calories, protein, carbs and fat."),
            ({"calories": 200}, "This log needs protein, carbs and fat."),
            (
                {"through": "2026-12-02"},
                "This log needs calories, protein, carbs and fat.",
            ),
        ):
            result = await _lk_call(
                client,
                era,
                "log_meal",
                {
                    "meal_type": "breakfast",
                    "description": "Eggs",
                    "logged_at": LK_AT,
                    **extra,
                },
            )
            assert result["isError"] is True, extra
            assert _lk_words(result) == f"Error: {said}{LK_NEXT_STEP}", extra
    assert table_state(kitchen) == before
