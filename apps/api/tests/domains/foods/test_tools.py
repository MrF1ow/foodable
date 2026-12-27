"""The foods tools on the real schema: who may call them, the guarded merge and
remove-usual (capture, refusal, undo), the merge's repointing, the OFF quality
columns and Open Food Facts served only from the fixtures."""

import json
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

import pytest

from foodable_api.core import food_source, recipe_follow
from foodable_api.core import product_score as ps
from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.db import run
from foodable_api.core.guard import undo_agent_action
from foodable_api.domains.foods import service
from foodable_api.domains.foods.repository import FoodsStore
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OTHER_HOUSEHOLD_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    served,
)
from tests.domains.foods.conftest import (
    CHEDDAR,
    CHEESE,
    CHEESE_STORE,
    COLA,
    EGG_CODE,
    EGG_OFF,
    EGGS,
    ELSEWHERE,
    HELD_BARE,
    HELD_CREAM,
    HELD_EGGS,
    HELD_FOIL,
    HELD_HALF,
    HELD_OATS,
    HELD_QUAKER,
    KIRKLAND,
    LARGE_EGGS,
    MILK,
    TILLAMOOK,
    call_tool,
    cheese,
    held,
    text,
)
from tests.support.off_fixtures import copy_locked

__all__ = ["cheese", "held"]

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


async def _numbers(real: RealDb, food_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select nutrition_source, calories::float, sugar_g::float, nutrition_basis "
        "from public.foods where id = %s",
        (food_id,),
    )[0]


async def test_a_food_made_from_a_lookup_keeps_its_source_and_a_later_scan_fills_it(
    seeded: RealDb,
) -> None:
    sent = {
        "name": "Cola",
        "barcode": COLA,
        "calories": 42,
        "protein_g": 0,
        "carbs_g": 10.6,
        "fat_g": 0,
        "nutrition_source": "openfoodfacts",
        "new_food": True,
    }
    made = await call_tool(OWNER, "upsert_food", sent)
    food_id = made["structuredContent"]["id"]
    assert (await _numbers(seeded, food_id))[:3] == ("openfoodfacts", 42, None)
    async with run(OWNER) as tx:
        await service.find_or_create_food_by_barcode(FoodsStore(tx), HOUSEHOLD_ID, COLA)
    assert await _numbers(seeded, food_id) == ("openfoodfacts", 42, 10.6, "100g")
    # Typing a number on it later is an edit, whatever source is sent along.
    await call_tool(
        OWNER,
        "upsert_food",
        {"food_id": food_id, "calories": 50, "nutrition_source": "openfoodfacts"},
    )
    assert (await _numbers(seeded, food_id))[:2] == ("manual", 50)


@pytest.mark.parametrize("sent", [100 / 3, 3.5999999999999996, 0.1 + 0.2, 1e-7 / 3])
async def test_a_number_longer_than_the_database_keeps_is_no_edit_when_sent_again(
    seeded: RealDb, sent: float
) -> None:
    numbers = {
        "calories": sent,
        "protein_g": 0,
        "carbs_g": 10.6,
        "fat_g": 0,
        "nutrition_source": "openfoodfacts",
    }
    made = await call_tool(
        OWNER, "upsert_food", {"name": "Thirds bar", "new_food": True, **numbers}
    )
    food_id = made["structuredContent"]["id"]
    stored = await _numbers(seeded, food_id)
    assert stored[:2] == ("openfoodfacts", pytest.approx(sent))
    await call_tool(OWNER, "upsert_food", {"food_id": food_id, **numbers})
    assert await _numbers(seeded, food_id) == stored
    # A number that differs in a digit the database keeps is an edit.
    await call_tool(
        OWNER,
        "upsert_food",
        {"food_id": food_id, **numbers, "calories": stored[1] * 1.01},
    )
    assert (await _numbers(seeded, food_id))[0] == "manual"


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


# ---- The local copy answers; nothing calls Open Food Facts


async def test_lookups_read_the_local_copy(seeded: RealDb) -> None:
    looked = await call_tool(OWNER, "lookup_barcode", {"barcode": COLA})
    assert text(looked).startswith("Sparkling Cola (Parity Beverages)")
    assert "Source: Open Food Facts (ODbL), barcode" in text(looked)
    found = await call_tool(OWNER, "search_food", {"query": "cola"})
    assert "Sparkling Cola" in text(found)
    assert (
        text(found)
        .rstrip()
        .endswith("Product data from Open Food Facts (ODbL), openfoodfacts.org")
    )


def _not_ready(real: RealDb) -> None:
    real.execute("update public.off_sync_state set ready = false where id = 1")


async def test_lookup_barcode_while_not_ready_answers_the_household_food(
    seeded: RealDb,
) -> None:
    seeded.execute(
        "insert into public.food_barcodes (household_id, barcode, food_id) "
        "values (%s, %s, %s)",
        (HOUSEHOLD_ID, COLA, MILK),
    )
    _not_ready(seeded)
    found = await call_tool(OWNER, "lookup_barcode", {"barcode": COLA})
    assert found.get("isError") is not True, text(found)
    assert text(found).startswith("Milk")
    assert f"[food_id: {MILK}]" in text(found)
    assert "still loading" not in text(found)
    assert "Open Food Facts (ODbL)" not in text(found)


async def test_lookup_barcode_while_not_ready_says_still_loading(
    seeded: RealDb,
) -> None:
    _not_ready(seeded)
    found = await call_tool(OWNER, "lookup_barcode", {"barcode": COLA})
    assert text(found) == food_source.STILL_LOADING


async def test_search_food_while_not_ready_lists_household_foods_only(
    seeded: RealDb,
) -> None:
    _not_ready(seeded)
    found = await call_tool(OWNER, "search_food", {"query": "eggs"})
    lines = text(found).splitlines()
    assert lines[0].startswith("Eggs")
    assert lines[-1] == (
        "The product database is still loading; these are household foods only."
    )
    assert "ODbL" not in text(found)


TL_BURRITO = "00000000-0000-4000-8000-0f00000000b1"
TL_WRAP = "00000000-0000-4000-8000-0f00000000b2"


def _tl_burrito(real: RealDb) -> None:
    """A quick-logged burrito: 850 kcal for one serving, in the per 100 g columns."""
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, calories, protein_g, carbs_g, fat_g, nutrition_source, "
        "quick_logged) values (%s, %s, 'food', 'Burrito', 'burrito', 'each', 850, 30, "
        "90, 35, 'manual', true)",
        (TL_BURRITO, HOUSEHOLD_ID),
    )


def _tl_usual(real: RealDb) -> None:
    """A product filed under the burrito with all four macros, 200 kcal per 100 g, as
    its usual."""
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "brand, generic_food_id, calories, protein_g, carbs_g, fat_g, "
        "nutrition_source) values (%s, %s, 'food', 'Deli wrap', 'deli wrap', 'Deli', "
        "%s, 200, 8, 20, 9, 'manual')",
        (TL_WRAP, HOUSEHOLD_ID, TL_BURRITO),
    )
    real.execute(
        "update public.foods set usual_product_id = %s where id = %s",
        (TL_WRAP, TL_BURRITO),
    )


def _tl_line(answer: dict[str, Any], name: str) -> str:
    (line,) = [x for x in text(answer).splitlines() if x.startswith(name)]
    return line


async def test_search_food_reads_one_serving_for_a_quick_logged_food_and_only_then(
    seeded: RealDb,
) -> None:
    _tl_burrito(seeded)
    found = await call_tool(OWNER, "search_food", {"query": "burrito"})
    (hit,) = found["structuredContent"]["foods"]
    assert (hit["name"], hit["serving"], hit["calories"]) == (
        "Burrito",
        "1 serving",
        850,
    )
    assert _tl_line(found, "Burrito").startswith("Burrito · 850 kcal per serving · ")
    # An ordinary food still reads per 100 g, and says nothing of servings.
    eggs = await call_tool(OWNER, "search_food", {"query": "eggs"})
    assert {h["serving"] for h in eggs["structuredContent"]["foods"]} == {"100 g"}
    assert "per serving" not in text(eggs)


async def test_search_food_reads_a_quick_log_under_a_usual_with_numbers_by_the_usual(
    seeded: RealDb,
) -> None:
    _tl_burrito(seeded)
    _tl_usual(seeded)
    found = await call_tool(OWNER, "search_food", {"query": "burrito"})
    burrito = next(
        h for h in found["structuredContent"]["foods"] if h["food_id"] == TL_BURRITO
    )
    # Its own numbers are not the ones in use, so it reads the usual's, per 100 g.
    assert (burrito["serving"], burrito["calories"]) == ("100 g", 200)
    assert "per serving" not in text(found)
    # When the usual goes the food is per serving again.
    seeded.execute(
        "update public.foods set archived_at = now() where id = %s", (TL_WRAP,)
    )
    gone = await call_tool(OWNER, "search_food", {"query": "burrito"})
    (hit,) = gone["structuredContent"]["foods"]
    assert (hit["serving"], hit["calories"]) == ("1 serving", 850)
    assert "850 kcal per serving" in text(gone)


async def test_get_food_says_a_quick_log_s_numbers_are_per_serving_while_they_are_in_use(
    seeded: RealDb,
) -> None:
    _tl_burrito(seeded)
    alone = await call_tool(OWNER, "get_food", {"food_id": TL_BURRITO})
    lines = text(alone).splitlines()
    assert lines[0].startswith("Burrito")
    assert lines[1] == "Its numbers are per serving, not per 100 g."
    eggs = await call_tool(OWNER, "get_food", {"food_id": EGGS})
    assert "per serving" not in text(eggs)
    # Nothing is added to the answer's structure: the same keys as any food's.
    assert set(alone["structuredContent"]) == set(eggs["structuredContent"])
    _tl_usual(seeded)
    under = await call_tool(OWNER, "get_food", {"food_id": TL_BURRITO})
    assert "per serving" not in text(under)
    assert under["structuredContent"]["effective"]["calories"] == 200


def _tl_goals(real: RealDb) -> None:
    """Daily goals for the owner, so a product check has a day to hold a serving to."""
    real.execute(
        "insert into public.nutrition_goals (user_id, daily_calories, daily_protein_g, "
        "daily_carbs_g, daily_fat_g) values (%s, 2000, 100, 250, 70)",
        (OWNER_ID,),
    )


def _tl_goal_lines(answer: dict[str, Any]) -> dict[str, str]:
    """The goal line of each nutrient a product check names, by nutrient."""
    (check,) = answer["structuredContent"]["checks"]
    return {
        n["detail"].split(",")[0]: n["detail"]
        for n in check["notices"]
        if n["code"] == "food.product_goal"
    }


@pytest.mark.parametrize(
    "weight", [None, 100.0, 340.0], ids=["no weight", "100 g", "340 g"]
)
async def test_rate_product_holds_a_quick_log_to_one_serving_whatever_weight_it_holds(
    seeded: RealDb, weight: float | None
) -> None:
    _tl_burrito(seeded)
    _tl_goals(seeded)
    seeded.execute(
        "update public.foods set grams_per_each = %s where id = %s",
        (weight, TL_BURRITO),
    )
    rated = await call_tool(
        OWNER, "rate_product", {"food_id": TL_BURRITO, "user_id": OWNER_ID}
    )
    lines = _tl_goal_lines(rated)
    # The numbers are one serving's: 850 kcal is the goal line, not 850 per 100 g
    # scaled by a weight (2890 for 340 g), and not dropped for want of one.
    assert lines["850 calories"] == "850 calories, 2000 calories left today"
    assert [k for k in lines if k.endswith("protein")] == ["30 g protein"]
    assert [k for k in lines if k.endswith("carbs")] == ["90 g carbs"]
    assert [k for k in lines if k.endswith("fat")] == ["35 g fat"]


async def test_rate_product_reads_a_food_that_is_not_a_quick_log_per_100_g_by_its_weight(
    seeded: RealDb,
) -> None:
    _tl_goals(seeded)
    rated = await call_tool(
        OWNER, "rate_product", {"food_id": EGGS, "user_id": OWNER_ID}
    )
    # Eggs: 143 kcal per 100 g and 50 g to an item.
    assert _tl_goal_lines(rated)["71.5 calories"] == (
        "71.5 calories, 2000 calories left today"
    )


async def test_rate_product_keeps_to_the_quick_log_s_own_numbers_under_a_usual(
    seeded: RealDb,
) -> None:
    _tl_burrito(seeded)
    _tl_usual(seeded)
    _tl_goals(seeded)
    seeded.execute(
        "update public.foods set grams_per_each = 340 where id = %s", (TL_BURRITO,)
    )
    rated = await call_tool(
        OWNER, "rate_product", {"food_id": TL_BURRITO, "user_id": OWNER_ID}
    )
    # The check reads the food's own row, as for any food, so it is still the
    # serving it was typed for.
    assert _tl_goal_lines(rated)["850 calories"] == (
        "850 calories, 2000 calories left today"
    )


async def test_rate_product_reads_no_per_100_g_sugar_for_a_quick_log_s_serving(
    seeded: RealDb,
) -> None:
    _tl_burrito(seeded)
    seeded.execute(
        "update public.foods set sugar_g = 12, saturated_fat_g = 9 where id = %s",
        (TL_BURRITO,),
    )
    rated = (await call_tool(OWNER, "rate_product", {"food_id": TL_BURRITO}))[
        "structuredContent"
    ]
    # One serving's sugar is no figure per 100 g, and the level scale is per 100 g.
    assert [(r["kind"], r["per_100g"], r["level"]) for r in rated["info_rows"]] == [
        ("sugars", None, None),
        ("saturated-fat", None, None),
    ]
    # The score reads the food's quality only, as before: none, so none.
    assert (rated["score"], rated["label"]) == (None, "not_enough_data")
    eggs = (await call_tool(OWNER, "rate_product", {"food_id": EGGS}))[
        "structuredContent"
    ]
    assert [r["kind"] for r in eggs["info_rows"]] == ["sugars", "saturated-fat"]


async def test_convert_quantity_of_a_quick_log_converts_nothing_by_weight_unless_a_usual_s_numbers_are_in_use(
    seeded: RealDb,
) -> None:
    _tl_burrito(seeded)
    seeded.execute(
        "update public.foods set grams_per_each = 340 where id = %s", (TL_BURRITO,)
    )

    async def convert(amount: float, unit: str, to_unit: str) -> dict[str, Any]:
        return (
            await call_tool(
                OWNER,
                "convert_quantity",
                {
                    "amount": amount,
                    "unit": unit,
                    "to_unit": to_unit,
                    "food_id": TL_BURRITO,
                },
            )
        )["structuredContent"]

    for amount, unit, to_unit in ((2, "each", "g"), (680, "g", "each")):
        refused = await convert(amount, unit, to_unit)
        assert (refused["ok"], refused["amount"]) == (False, None)
        assert refused["factors_used"] == []
        # The numbers are one serving's: setting what one weighs would change nothing.
        assert refused["reason"] == "missing_grams_per_each"
        assert refused["message"] == (
            f"Burrito's numbers are for one serving, so {unit} and {to_unit} cannot "
            "be converted. Nothing converts it by weight until its real numbers per "
            "100 g are typed."
        )
    # A conversion the unit table makes alone, or a density alone, is as for any food.
    table = await convert(500, "g", "oz")
    assert (table["ok"], table["amount"]) == (True, 17.6)
    assert (await convert(2, "each", "each"))["ok"] is True
    no_density = await convert(100, "g", "ml")
    assert no_density["reason"] == "missing_grams_per_ml"
    assert "Set its grams per ml" in no_density["message"]
    # The weight is read again once a macro is typed and the mark goes.
    seeded.execute(
        "update public.foods set quick_logged = false where id = %s", (TL_BURRITO,)
    )
    weighed = await convert(2, "each", "g")
    assert (weighed["ok"], weighed["amount"]) == (True, 680)
    # Under a usual with numbers its own numbers are not in use: its weights apply as
    # for any food (the usual has none here, so the weight typed on the food is read).
    seeded.execute(
        "update public.foods set quick_logged = true where id = %s", (TL_BURRITO,)
    )
    _tl_usual(seeded)
    under = await convert(2, "each", "g")
    assert (under["ok"], under["amount"]) == (True, 680)
    assert [(f["factor"], f["value"], f["source"]) for f in under["factors_used"]] == [
        ("grams_per_each", 340, "food")
    ]
    seeded.execute(
        "update public.foods set grams_per_each = 50 where id = %s", (TL_WRAP,)
    )
    by_usual = await convert(2, "each", "g")
    assert (by_usual["ok"], by_usual["amount"]) == (True, 100)


async def test_convert_quantity_of_a_product_reads_no_weight_of_the_quick_log_it_is_filed_under(
    seeded: RealDb,
) -> None:
    _tl_burrito(seeded)
    seeded.execute(
        "update public.foods set grams_per_each = 340, grams_per_ml = 0.5 "
        "where id = %s",
        (TL_BURRITO,),
    )
    seeded.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "generic_food_id, calories, protein_g, carbs_g, fat_g, nutrition_source) "
        "values (%s, %s, 'food', 'Deli wrap', 'deli wrap', %s, 200, 8, 20, 9, "
        "'manual')",
        (TL_WRAP, HOUSEHOLD_ID, TL_BURRITO),
    )

    async def convert(amount: float, unit: str, to_unit: str) -> dict[str, Any]:
        args = {"amount": amount, "unit": unit, "to_unit": to_unit, "food_id": TL_WRAP}
        return (await call_tool(OWNER, "convert_quantity", args))["structuredContent"]

    for amount, unit, to_unit in ((1, "each", "g"), (300, "g", "each")):
        refused = await convert(amount, unit, to_unit)
        assert (refused["ok"], refused["reason"], refused["message"]) == (
            False,
            "missing_grams_per_each",
            # The product is what lacks a weight: one set on the quick log would not do.
            f"Deli wrap has no grams per item, so {unit} and {to_unit} cannot be "
            "converted. Set what one weighs.",
        )
    # A density is no weight per piece: the plain food's is read as before.
    assert (await convert(100, "ml", "g"))["amount"] == 50
    seeded.execute(
        "update public.foods set grams_per_each = 120 where id = %s", (TL_WRAP,)
    )
    assert (await convert(1, "each", "g"))["amount"] == 120
    # With a usual's numbers in use, or the mark gone, it is as for any plain food.
    seeded.execute(
        "update public.foods set grams_per_each = null where id = %s", (TL_WRAP,)
    )
    for change in (
        "update public.foods set usual_product_id = %s where id = %s",
        "update public.foods set usual_product_id = null, quick_logged = false "
        "where %s::uuid is not null and id = %s",
    ):
        seeded.execute(change, (TL_WRAP, TL_BURRITO))
        assert (await convert(1, "each", "g"))["amount"] == 340


async def test_a_barcode_on_a_quick_log_reads_per_serving_until_a_usual_s_numbers_are_in_use(
    seeded: RealDb,
) -> None:
    _tl_burrito(seeded)
    seeded.execute(
        "insert into public.food_barcodes (household_id, barcode, food_id) "
        "values (%s, '12345678', %s)",
        (HOUSEHOLD_ID, TL_BURRITO),
    )

    async def read() -> list[str]:
        async with run(OWNER) as tx:
            hit = await service.household_barcode_hit(
                FoodsStore(tx), HOUSEHOLD_ID, "12345678"
            )
        assert hit is not None
        body = service.format_household_barcode_hit(hit[0], "12345678", None)
        return body.splitlines()[1:3]

    quick = await read()
    assert quick[0] == "Serving: 1 serving"
    assert quick[1].startswith("Calories: 850 kcal")
    _tl_usual(seeded)
    under = await read()
    assert under[0] == "Serving: 100 g"
    assert under[1].startswith("Calories: 200 kcal")


async def test_a_copy_that_cannot_be_read_does_not_say_still_loading(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(food_source, "LOOKUP_TIMEOUT_MS", 200)
    with copy_locked(seeded.owner_url):
        looked = await call_tool(OWNER, "lookup_barcode", {"barcode": COLA})
        searched = await call_tool(OWNER, "search_food", {"query": "eggs"})
    assert text(looked) == food_source.READ_FAILED
    assert text(searched).splitlines()[-1] == (
        "The product database could not be read just now; these are household "
        "foods only."
    )
    assert "still loading" not in text(looked) + text(searched)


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

    async def noted(
        _actor: object, _household: str, ids: Any, *, refresh_fallbacks: bool = False
    ) -> None:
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

    async def noted(
        _actor: object, _household: str, ids: Any, *, refresh_fallbacks: bool = False
    ) -> None:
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


# ---- The score a food answers
#
# The score a food answers: ``get_food``'s ``score`` and ``score_label`` (the tool
# and its REST route, which answer the same), the rule that picks the row whose quality
# a badge reads, and the badge of an Open Food Facts hit.
YOGURT = "00000000-0000-4000-8000-1b0000000001"  # a, 1, b, no additives
MIX = "00000000-0000-4000-8000-1b0000000002"  # c, 3, nothing else known
BARE = "00000000-0000-4000-8000-1b0000000003"  # no quality data at all
SALT = "00000000-0000-4000-8000-1b0000000004"  # a supply with quality data
PLAIN_MILK = "00000000-0000-4000-8000-1b0000000005"  # plain food, usual product BRAND
BRAND = "00000000-0000-4000-8000-1b0000000006"
PLAIN = "00000000-0000-4000-8000-1b0000000007"  # plain food, no usual, no numbers
OATS = "00000000-0000-4000-8000-1b0000000008"  # plain food, no usual, own a, 1, b
BLANK = "00000000-0000-4000-8000-1b0000000009"  # plain food, usual has no data
NOTHING = "00000000-0000-4000-8000-1b000000000a"  # the usual product, no data
ARCHIVED = "00000000-0000-4000-8000-1b000000000b"  # plain food, usual archived
GONE = "00000000-0000-4000-8000-1b000000000c"  # the archived usual: c, 3

NOT_ENOUGH = (None, "not_enough_data")
type Quality = tuple[str | None, int | None, str | None, list[str] | None]
FULL: Quality = ("a", 1, "b", [])
PART: Quality = ("c", 3, None, None)


def _scored_food(
    real: RealDb,
    food_id: str,
    name: str,
    *,
    kind: str = "food",
    quality: Quality | None = None,
    generic: str | None = None,
    archived: bool = False,
    nutrition: bool = False,
) -> None:
    nutriscore, nova, eco, additives = quality or (None, None, None, None)
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "generic_food_id, nutriscore_grade, nova_group, ecoscore_grade, "
        "additives_tags, off_quality_fetched_at, archived_at, calories) "
        "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
        "case when %s then now() end, case when %s then now() end, %s)",
        (
            food_id,
            HOUSEHOLD_ID,
            kind,
            name,
            name.lower(),
            generic,
            nutriscore,
            nova,
            eco,
            additives,
            quality is not None,  # quality exists once it has been fetched
            archived,
            100 if nutrition else None,
        ),
    )


def _usual(real: RealDb, plain: str, product: str) -> None:
    real.execute(
        "update public.foods set usual_product_id = %s where id = %s", (product, plain)
    )


@pytest.fixture
def scored(seeded: RealDb) -> RealDb:
    _scored_food(seeded, YOGURT, "Yogurt", quality=FULL, nutrition=True)
    _scored_food(seeded, MIX, "Trail mix", quality=PART, nutrition=True)
    _scored_food(seeded, BARE, "Bare", nutrition=True)
    _scored_food(seeded, SALT, "Salt", kind="supply", quality=FULL)
    _scored_food(seeded, PLAIN_MILK, "Milk plain")
    _scored_food(seeded, BRAND, "Brand milk", quality=PART, generic=PLAIN_MILK)
    _usual(seeded, PLAIN_MILK, BRAND)
    _scored_food(seeded, PLAIN, "Plain")
    _scored_food(seeded, OATS, "Oats", quality=FULL)
    _scored_food(seeded, BLANK, "Blank", quality=FULL)
    _scored_food(seeded, NOTHING, "Nothing", generic=BLANK)
    _usual(seeded, BLANK, NOTHING)
    _scored_food(seeded, ARCHIVED, "Archived", quality=FULL)
    _scored_food(seeded, GONE, "Gone", quality=PART, generic=ARCHIVED, archived=True)
    _usual(seeded, ARCHIVED, GONE)
    return seeded


def _planet_for(real: RealDb, user_id: str) -> None:
    real.execute(
        "insert into public.member_score_settings (user_id, household_id, preset) "
        "values (%s, %s, 'planet')",
        (user_id, HOUSEHOLD_ID),
    )


async def _answer(actor: UserActor | HouseholdActor, food_id: str) -> dict[str, Any]:
    result = await call_tool(actor, "get_food", {"food_id": food_id})
    assert result.get("isError") is not True, text(result)
    return result["structuredContent"]


def _badge(answer: Mapping[str, Any]) -> tuple[int | None, str]:
    return answer["score"], answer["score_label"]


async def _rest(
    real: RealDb, path: str, user_id: str = OWNER_ID
) -> tuple[int, dict[str, Any]]:
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", await create_session(user_id, None, None))
        answer = await client.get(path)
    return answer.status_code, answer.json()


# ---- get_food


async def test_get_food_answers_the_score_its_quality_earns(scored: RealDb) -> None:
    assert _badge(await _answer(OWNER, YOGURT)) == (96, "good")
    assert _badge(await _answer(OWNER, MIX)) == (43, "middling")


async def test_the_rest_route_answers_the_same_score_as_the_tool(
    scored: RealDb,
) -> None:
    for food in (YOGURT, MIX, BARE, SALT, PLAIN_MILK, PLAIN, OATS):
        status, body = await _rest(scored, f"/api/v1/foods/foods/{food}")
        assert status == 200, body
        assert _badge(body) == _badge(await _answer(OWNER, food)), food


async def test_a_person_s_own_settings_change_the_score_get_food_answers(
    scored: RealDb,
) -> None:
    _planet_for(scored, MEMBER_ID)
    # Planet puts half the weight on the environment: a food with no ecoscore has
    # too little data left to score.
    assert _badge(await _answer(MEMBER, MIX)) == NOT_ENOUGH
    assert _badge(await _answer(MEMBER, YOGURT)) == (85, "good")
    assert _badge(await _answer(OWNER, MIX)) == (43, "middling")
    status, body = await _rest(scored, f"/api/v1/foods/foods/{MIX}", MEMBER_ID)
    assert (status, _badge(body)) == (200, NOT_ENOUGH)


async def test_the_household_token_scores_for_the_household_default(
    scored: RealDb,
) -> None:
    # It has no settings of its own: Balanced, then whatever the household chose.
    assert _badge(await _answer(BOT, MIX)) == (43, "middling")
    scored.execute(
        "update public.households set household_preferences = %s::jsonb where id = %s",
        (
            json.dumps({"score.default": {"preset": "planet", "weights": None}}),
            HOUSEHOLD_ID,
        ),
    )
    assert _badge(await _answer(BOT, MIX)) == NOT_ENOUGH
    # A person who has made no choice of their own is on it too.
    assert _badge(await _answer(OWNER, MIX)) == NOT_ENOUGH


async def test_a_plain_food_is_scored_by_its_usual_product(scored: RealDb) -> None:
    got = await _answer(OWNER, PLAIN_MILK)
    assert _badge(got) == _badge(await _answer(OWNER, BRAND)) == (43, "middling")


async def test_a_plain_food_with_no_usual_shows_its_own_score(scored: RealDb) -> None:
    assert _badge(await _answer(OWNER, OATS)) == (96, "good")


async def test_a_plain_food_whose_usual_is_archived_shows_its_own_score(
    scored: RealDb,
) -> None:
    assert _badge(await _answer(OWNER, ARCHIVED)) == (96, "good")


# What has no score: a product with no quality data, a supply, and a plain food with
# no numbers at all, whatever the person's settings.


@pytest.mark.parametrize(
    "food",
    [BARE, SALT, PLAIN, BLANK, NOTHING],
    ids=[
        "a product with no quality data",
        "a supply with quality data",
        "a plain food with no numbers at all",
        "a plain food whose usual product has no quality data",
        "that product",
    ],
)
async def test_what_has_no_quality_data_has_no_score(scored: RealDb, food: str) -> None:
    for actor in (OWNER, MEMBER, BOT):
        assert _badge(await _answer(actor, food)) == NOT_ENOUGH
    status, body = await _rest(scored, f"/api/v1/foods/foods/{food}")
    assert (status, _badge(body)) == (200, NOT_ENOUGH)
    page = await _rest(scored, "/api/v1/views/kitchen-pages/fridge")
    row = {r["id"]: r for r in page[1]["page"]["foods"]["foods"]}[food]
    assert (row["score"], row["score_label"]) == NOT_ENOUGH


# ---- the rule that picks the row a badge reads


@dataclass(frozen=True)
class Row:
    id: str
    household_id: str = "h"
    kind: str = "food"
    generic_food_id: str | None = None
    usual_product_id: str | None = None
    fallback_product_id: str | None = None
    fallback_off: dict[str, Any] | None = None
    calories: float | None = None
    protein_g: float | None = None
    carbs_g: float | None = None
    fat_g: float | None = None
    fiber_g: float | None = None
    sugar_g: float | None = None
    alcohol_g: float | None = None
    caffeine_mg: float | None = None
    nutrition_source: str | None = None
    archived_at: str | None = None
    off_quality: ps.ScoreQuality | None = None


GOOD = ps.ScoreQuality("a", 1, "b", [])
MEH = ps.ScoreQuality("c", 3, None, None)
BALANCED = ps.SCORE_PRESETS["balanced"]


def _by_id(*rows: Row) -> dict[str, Row]:
    return {row.id: row for row in rows}


def test_a_food_reads_its_own_quality_unless_it_has_a_usual_product() -> None:
    plain = Row("p", off_quality=GOOD)
    assert service.badge_source(plain, _by_id(plain)) is plain


def test_a_plain_food_reads_its_usual_product_found_live_and_filed_under_it() -> None:
    product = Row("u", generic_food_id="p", off_quality=MEH)
    plain = Row("p", usual_product_id="u", off_quality=GOOD)
    assert service.badge_source(plain, _by_id(plain, product)) is product


@pytest.mark.parametrize(
    "usual",
    [
        Row("u", generic_food_id="p", archived_at="2026-01-01", off_quality=MEH),
        Row("u", generic_food_id="other", off_quality=MEH),
        Row("u", off_quality=MEH),
    ],
    ids=["archived", "filed under another food", "filed under no food"],
)
def test_a_usual_that_is_not_live_and_filed_under_the_food_leaves_it_its_own(
    usual: Row,
) -> None:
    plain = Row("p", usual_product_id="u", off_quality=GOOD)
    assert service.badge_source(plain, _by_id(plain, usual)) is plain


def test_a_usual_product_that_is_not_among_the_rows_leaves_the_food_its_own() -> None:
    plain = Row("p", usual_product_id="missing", off_quality=GOOD)
    assert service.badge_source(plain, _by_id(plain)) is plain


def test_a_product_reads_its_own_even_when_it_names_a_usual() -> None:
    # Only a plain food reads through; a product (it has a plain food) never does,
    # not even from a row that is filed under it.
    under = Row("o", generic_food_id="u", off_quality=MEH)
    product = Row("u", generic_food_id="p", usual_product_id="o", off_quality=GOOD)
    assert service.badge_source(product, _by_id(product, under)) is product


def test_a_supply_has_no_row_to_read() -> None:
    supply = Row("s", kind="supply", off_quality=GOOD)
    assert service.badge_source(supply, _by_id(supply)) is None
    assert service.food_badge(supply, _by_id(supply), BALANCED) == NOT_ENOUGH


def test_a_food_badge_is_the_score_of_the_row_it_reads() -> None:
    product = Row("u", generic_food_id="p", off_quality=MEH)
    plain = Row("p", usual_product_id="u", off_quality=GOOD)
    got = service.food_badge(plain, _by_id(plain, product), BALANCED)
    assert got == (43, "middling")
    assert got == ps.badge_of(MEH, BALANCED)


def _full(id: str, **rest: Any) -> Row:
    """A row with all four macros set, plus whatever else the test names."""
    return Row(id, calories=143.0, protein_g=12.6, carbs_g=0.7, fat_g=9.5, **rest)


def test_a_food_held_by_a_fallback_product_reads_that_product_s_quality() -> None:
    product = _full("f", generic_food_id="p", off_quality=MEH)
    plain = Row("p", fallback_product_id="f", off_quality=GOOD)
    assert service.badge_source(plain, _by_id(plain, product)) is product
    assert service.food_badge(plain, _by_id(plain, product), BALANCED) == (
        ps.badge_of(MEH, BALANCED)
    )
    bare = _full("f", generic_food_id="p")
    assert service.food_badge(plain, _by_id(plain, bare), BALANCED) == NOT_ENOUGH


def test_a_usual_product_and_custom_numbers_are_read_before_a_fallback() -> None:
    fallback = _full("f", generic_food_id="p", off_quality=MEH)
    usual = Row(
        "u",
        generic_food_id="p",
        calories=10.0,
        off_quality=ps.ScoreQuality("e", 4, "f", []),
    )
    held = Row("p", usual_product_id="u", fallback_product_id="f", off_quality=GOOD)
    assert service.badge_source(held, _by_id(held, usual, fallback)) is usual
    typed = _full("p", fallback_product_id="f", nutrition_source="manual")
    assert service.badge_source(typed, _by_id(typed, fallback)) is typed
    scanned = _full("p", fallback_product_id="f", nutrition_source="openfoodfacts")
    assert service.badge_source(scanned, _by_id(scanned, fallback)) is fallback


def test_a_usual_with_no_nutrients_beside_a_fallback_gives_way_to_it() -> None:
    # The numbers come from the fallback, so the score does: the usual product has
    # nothing to score the numbers by. It stays the food's usual (its store, its
    # factors); only the badge looks past it.
    fallback = _full("f", generic_food_id="p", off_quality=MEH)
    usual = Row("u", generic_food_id="p", off_quality=ps.ScoreQuality("e", 4, "f", []))
    held = Row("p", usual_product_id="u", fallback_product_id="f", off_quality=GOOD)
    rows = _by_id(held, usual, fallback)
    assert service.badge_source(held, rows) is fallback
    assert service.food_badge(held, rows, BALANCED) == ps.badge_of(MEH, BALANCED)
    kept = food_source.off_fallback_row(
        EGG_OFF | {"nutriscore_grade": "c", "nova_group": 3}, EGG_CODE
    )
    off_held = Row("p", usual_product_id="u", fallback_off=kept, off_quality=GOOD)
    quality = service.badge_quality(off_held, _by_id(off_held, usual))
    assert quality == service.food_quality_from_hit(cast("dict[str, Any]", kept))


def test_a_usual_with_no_nutrients_and_no_usable_fallback_is_read_as_it_always_was() -> (
    None
):
    # With no fallback to give the numbers the usual is still the row the badge reads,
    # with no numbers on the food and over custom numbers: it has no nutrients but it
    # has quality data, so it gives its score.
    usual = Row("u", generic_food_id="p", off_quality=MEH)
    none = Row("p", usual_product_id="u", off_quality=GOOD)
    assert service.badge_source(none, _by_id(none, usual)) is usual
    assert service.food_badge(none, _by_id(none, usual), BALANCED) == (
        ps.badge_of(MEH, BALANCED)
    )
    typed = _full("p", usual_product_id="u", nutrition_source="manual")
    assert service.badge_source(typed, _by_id(typed, usual)) is usual
    assert service.food_badge(typed, _by_id(typed, usual), BALANCED) == (
        ps.badge_of(MEH, BALANCED)
    )
    unusable = _full("f", generic_food_id="p", archived_at="2026-01-01")
    held = Row("p", usual_product_id="u", fallback_product_id="f", off_quality=GOOD)
    assert service.badge_source(held, _by_id(held, usual, unusable)) is usual


@pytest.mark.parametrize(
    "product",
    [
        _full("f", generic_food_id="p", archived_at="2026-01-01", off_quality=MEH),
        _full("f", generic_food_id="other", off_quality=MEH),
        _full("f", household_id="elsewhere", generic_food_id="p", off_quality=MEH),
        Row("f", generic_food_id="p", calories=1.0, off_quality=MEH),
    ],
    ids=[
        "archived",
        "filed under another food",
        "of another household",
        "short of a macro",
    ],
)
def test_a_fallback_product_a_food_cannot_use_leaves_it_its_own_quality(
    product: Row,
) -> None:
    plain = Row("p", fallback_product_id="f", off_quality=GOOD)
    assert service.badge_source(plain, _by_id(plain, product)) is plain
    assert service.badge_source(plain, _by_id(plain)) is plain


def test_a_food_held_by_an_open_food_facts_fallback_reads_the_quality_it_keeps() -> (
    None
):
    kept = food_source.off_fallback_row(
        EGG_OFF | {"nutriscore_grade": "c", "nova_group": 3}, EGG_CODE
    )
    assert kept is not None
    plain = Row("p", fallback_off=kept, off_quality=GOOD)
    assert service.badge_source(plain, _by_id(plain)) is plain
    quality = service.badge_quality(plain, _by_id(plain))
    assert quality == service.food_quality_from_hit(kept)
    assert (quality.nutriscore_grade, quality.nova_group) == ("c", 3)  # pyright: ignore[reportOptionalMemberAccess]
    assert service.food_badge(plain, _by_id(plain), BALANCED) == ps.badge_of(
        ps.ScoreQuality("c", 3, None, None), BALANCED
    )
    typed = _full("p", fallback_off=kept, off_quality=GOOD)
    assert service.badge_quality(typed, _by_id(typed)) == GOOD
    per_serving = food_source.off_fallback_row(
        {"product_name": "Bar", "nutriments": {"energy-kcal_serving": 150}}, EGG_CODE
    )
    unusable = Row(
        "p", fallback_off=cast("dict[str, Any]", per_serving), off_quality=GOOD
    )
    assert service.badge_quality(unusable, _by_id(unusable)) == GOOD


def test_no_quality_is_no_score_and_too_little_is_no_score() -> None:
    assert ps.badge_of(None, BALANCED) == NOT_ENOUGH
    assert ps.badge_of(ps.ScoreQuality(), BALANCED) == NOT_ENOUGH
    assert ps.score_quality_from(None) is None


def test_the_badge_of_a_quality_is_what_score_product_answers() -> None:
    for quality in (GOOD, MEH, ps.ScoreQuality("e", 4, "f", [])):
        for weights in ps.SCORE_PRESETS.values():
            scored = ps.score_product(quality, weights)
            assert ps.badge_of(quality, weights) == (scored.score, scored.label)


# ---- Open Food Facts hits


def _hit(**quality: Any) -> dict[str, Any]:
    return {"barcode": "1", "quality": {"fetched_at": "2026-01-01", **quality}}


def test_a_hit_is_scored_by_the_quality_it_carries() -> None:
    hit = _hit(
        nutriscore_grade="a", nova_group=1, ecoscore_grade="b", additives_tags=[]
    )
    assert service.hit_badge(hit, BALANCED) == (96, "good")
    assert service.hit_badge(hit, ps.SCORE_PRESETS["planet"]) == (85, "good")


def test_a_hit_with_no_quality_has_no_score() -> None:
    assert service.hit_badge({"barcode": "1"}, BALANCED) == NOT_ENOUGH
    assert service.hit_badge({"barcode": "1", "quality": None}, BALANCED) == NOT_ENOUGH
    assert service.hit_badge(_hit(), BALANCED) == NOT_ENOUGH


# ---- additive: nothing a reader of the answers had is removed or renamed

# What ``get_food`` answered before it carried a score.
BEFORE = {
    "id", "kind", "name", "brand", "default_unit", "grams_per_each", "grams_per_ml",
    "calories", "protein_g", "carbs_g", "fat_g", "fiber_g", "sugar_g", "alcohol_g",
    "caffeine_mg", "nutrition_source", "allergens", "aliases", "barcodes",
    "archived", "generic_food_id", "usual_product_id", "usual_store_id",
    "usual_amount", "usual_unit", "products", "effective", "quality", "notices",
}  # fmt: skip


async def test_get_food_keeps_every_field_it_had_and_adds_the_two_of_the_score(
    scored: RealDb,
) -> None:
    got = await _answer(OWNER, YOGURT)
    assert set(got) == BEFORE | {"score", "score_label"}
    status, body = await _rest(scored, f"/api/v1/foods/foods/{YOGURT}")
    assert status == 200
    assert set(body) == BEFORE | {"score", "score_label"}


async def test_the_catalog_row_a_page_loaded_before_the_release_reads_is_unchanged(
    scored: RealDb,
) -> None:
    """A row keeps every field; the score is two more after them, then the catalog's
    effective numbers and ``needs_macros``, the food's quick-log mark and whether its
    numbers are per serving, and the two fields the score reads that are never sent.
    The model's own defaults are "no score", and ``/food-rows`` answers each row's real
    badge."""
    from foodable_api.domains.foods.schemas import FoodRow

    fields = list(FoodRow.model_fields)
    assert fields[-8:] == [
        "score",
        "score_label",
        "effective",
        "needs_macros",
        "quick_logged",
        "per_serving",
        "fallback_product_id",
        "fallback_off",
    ]
    assert FoodRow.model_fields["score"].get_default() is None
    assert FoodRow.model_fields["score_label"].get_default() == "not_enough_data"
    status, body = await _rest(scored, "/api/v1/foods/food-rows")
    assert status == 200, body
    got = {r["id"]: (r["score"], r["score_label"]) for r in body["foods"]}
    assert got[YOGURT] == (96, "good")
    assert got[BARE] == NOT_ENOUGH
    assert all(set(r) >= {"score", "score_label"} for r in body["foods"])
    assert all(
        {"effective", "needs_macros", "quick_logged", "per_serving"} <= set(r)
        and not {"fallback_product_id", "fallback_off"} & set(r)
        for r in body["foods"]
    )


# ---- every printed value of each kind, as the input of the surfaces that take it

IDS = [
    "",
    "0",
    "-1",
    "not-a-uuid",
    "00000000-0000-0000-0000-000000000000",
    "3F2504E0-4F89-11D3-9A0C-0305E82C3301",
    "id with space",
    "../x",
    "a" * 200,
]
# What each answers: the status of the REST route and of the product page's view,
# and whether the tool's error says the food is unknown (a well-formed id) or the id
# could not be read. Never an error of the server's.
IDS_SEEN = {
    "": (404, 404, "invalid"),
    "0": (422, 422, "invalid"),
    "-1": (422, 422, "invalid"),
    "not-a-uuid": (422, 422, "invalid"),
    "00000000-0000-0000-0000-000000000000": (404, 200, "unknown"),
    "3F2504E0-4F89-11D3-9A0C-0305E82C3301": (404, 200, "unknown"),
    "id with space": (422, 422, "invalid"),
    "../x": (404, 404, "invalid"),
    "a" * 200: (422, 422, "invalid"),
}


async def test_every_printed_id_is_a_plain_refusal_where_a_food_id_is_taken(
    scored: RealDb,
) -> None:
    assert set(IDS) == set(IDS_SEEN)
    for value in IDS:
        rest_status, view_status, tool_says = IDS_SEEN[value]
        quoted = urllib.parse.quote(value, safe="")
        got, _ = await _rest(scored, f"/api/v1/foods/foods/{quoted}")
        assert got == rest_status, repr(value)
        got, body = await _rest(
            scored, f"/api/v1/views/kitchen-pages/products/{quoted}"
        )
        assert got == view_status, repr(value)
        if got == 200:
            assert body["page"]["product"] is None, repr(value)  # the 404 page
        result = await call_tool(OWNER, "get_food", {"food_id": value})
        assert result["isError"] is True, repr(value)
        want = "Unknown food." if tool_says == "unknown" else "Failed to load food"
        assert want in text(result), repr(value)


NUMBERS = [
    "",
    "0",
    "-0",
    "-1",
    "007",
    " 7 ",
    "0.1",
    "1,5",
    "1e9",
    "9007199254740993",
    "NaN",
    "Infinity",
    "٣",
]


def test_every_printed_number_as_a_hit_s_processing_group_is_read_as_a_group_or_none() -> (
    None
):
    """The quality of a hit is read again as it was made (``parseFloat`` for text):
    a ``nova_group`` that is not 1, 2, 3 or 4 counts as unknown, the same as a hit
    with none, and never fails the page."""
    base: dict[str, Any] = {
        "nutriscore_grade": "a",
        "ecoscore_grade": "b",
        "additives_tags": [],
    }
    without = service.hit_badge(_hit(**base, nova_group=None), BALANCED)
    group_one = service.hit_badge(_hit(**base, nova_group=1), BALANCED)
    assert without == (94, "good")
    assert group_one == (96, "good")
    # "1,5" is read as ``parseFloat`` reads it, up to the comma: group 1.
    reads_as_one = {"1,5"}
    for value in NUMBERS:
        got = service.hit_badge(_hit(**base, nova_group=value), BALANCED)
        assert got == (group_one if value in reads_as_one else without), repr(value)
    # A group that is one counts, as a number or as text.
    for group in (1, 1.0, "1", " 1 "):
        got = service.hit_badge(_hit(**base, nova_group=group), BALANCED)
        assert got == group_one, group


def test_every_printed_number_as_a_stored_weight_leaves_the_balanced_default() -> None:
    """A custom choice whose weights are not all whole numbers from 0 to 100 is no
    choice (Balanced), so a stored weight that is text never reaches the score."""
    for value in NUMBERS:
        weights = {
            "nutrition": value,
            "processing": 25,
            "additives": 20,
            "environment": 15,
        }
        row = ps.MemberScoreSettings(
            "custom", cast("Mapping[str, float]", weights), True, True
        )
        settings = ps.viewer_score_settings(row, None)
        assert settings.weights == dict(BALANCED), repr(value)


async def test_every_printed_number_stored_as_a_weight_scores_a_page_as_balanced(
    scored: RealDb,
) -> None:
    for value in NUMBERS:
        scored.execute("delete from public.member_score_settings")
        weights = {
            "nutrition": value,
            "processing": 25,
            "additives": 20,
            "environment": 15,
        }
        scored.execute(
            "insert into public.member_score_settings (user_id, household_id, preset, "
            "weights) values (%s, %s, 'custom', %s::jsonb)",
            (MEMBER_ID, HOUSEHOLD_ID, json.dumps(weights)),
        )
        assert _badge(await _answer(MEMBER, YOGURT)) == (96, "good"), repr(value)


TEXTS = [
    "",
    " ",
    "a\nb",
    "tab\there",
    "a\u0000b",
    "👩‍👩‍👧",
    "אבג",
    "<script>",
    "'; --",
    "x" * 10000,
]


async def test_every_printed_text_as_the_search_words_is_answered_with_hits_or_none(
    scored: RealDb,
) -> None:
    # What the words can find carries its badge ...
    status, body = await _rest(scored, "/api/v1/views/log-pages/search/off?q=cola")
    assert status == 200, body
    [hit] = body["hits"]
    assert set(hit) >= {"score", "score_label"}
    # ... and no printed text fails the page, whether it finds anything or not.
    for value in TEXTS:
        quoted = urllib.parse.quote(value, safe="")
        status, body = await _rest(
            scored, f"/api/v1/views/log-pages/search/off?q={quoted}"
        )
        assert status == 200, (repr(value[:20]), body)
        for hit in body["hits"]:
            assert set(hit) >= {"score", "score_label"}
        status, body = await _rest(scored, f"/api/v1/views/log-pages/search?q={quoted}")
        assert status == 200, repr(value[:20])


async def test_every_printed_text_as_a_food_name_is_scored_like_any_other(
    scored: RealDb,
) -> None:
    names = [t for t in TEXTS if t.strip() and "\u0000" not in t and len(t) < 500]
    for n, name in enumerate(names):
        _scored_food(
            scored,
            f"00000000-0000-4000-8000-1c00000000{n:02d}",
            name,
            quality=FULL,
        )
    status, body = await _rest(scored, "/api/v1/views/kitchen-pages/fridge")
    assert status == 200, body
    rows = {r["name"]: r for r in body["page"]["foods"]["foods"]}
    for name in names:
        assert (rows[name]["score"], rows[name]["score_label"]) == (96, "good"), name


# ---- a food held by a stored fallback reads the fallback's numbers


def _keys(value: Any) -> set[str]:
    """Every key at any depth of a JSON answer."""
    if isinstance(value, dict):
        found = set(cast("dict[str, Any]", value))
        for inner in cast("dict[str, Any]", value).values():
            found |= _keys(inner)
        return found
    if isinstance(value, list):
        found_in_list: set[str] = set()
        for item in cast("list[Any]", value):
            found_in_list |= _keys(item)
        return found_in_list
    return set()


async def test_get_food_answers_a_fallback_only_food_with_the_fallback_s_numbers(
    held: RealDb,
) -> None:
    by_product = (await call_tool(MEMBER, "get_food", {"food_id": HELD_OATS}))[
        "structuredContent"
    ]
    assert (by_product["calories"], by_product["protein_g"]) == (379, 13)
    assert by_product["nutrition_source"] == "manual"
    assert by_product["effective"]["calories"] == 379
    by_off = (await call_tool(MEMBER, "get_food", {"food_id": HELD_EGGS}))[
        "structuredContent"
    ]
    assert (by_off["calories"], by_off["fat_g"]) == (143, 9.5)
    assert by_off["nutrition_source"] == "openfoodfacts"
    assert by_off["effective"]["calories"] == 143


async def test_get_food_never_names_the_fallback_product_it_reads(
    held: RealDb,
) -> None:
    for food in (HELD_OATS, HELD_EGGS):
        answer = (await call_tool(MEMBER, "get_food", {"food_id": food}))[
            "structuredContent"
        ]
        assert answer["calories"] is not None
        assert answer["effective"]["product"] is None
        assert (answer["usual_product_id"], answer["generic_food_id"]) == (None, None)
        assert not {k for k in _keys(answer) if "fallback" in k}
    off = json.dumps(
        (await call_tool(MEMBER, "get_food", {"food_id": HELD_EGGS}))[
            "structuredContent"
        ]
    )
    for named in ("Free Range Eggs", "Happy Hens", EGG_CODE):
        assert named not in off


async def test_search_food_answers_a_fallback_only_food_with_the_fallback_s_numbers(
    held: RealDb,
) -> None:
    found = await call_tool(MEMBER, "search_food", {"query": "oats"})
    hits = {h["food_id"]: h for h in found["structuredContent"]["foods"]}
    assert (hits[HELD_OATS]["calories"], hits[HELD_OATS]["protein_g"]) == (379, 13)
    assert hits[HELD_QUAKER]["calories"] == 379
    eggs = await call_tool(MEMBER, "search_food", {"query": "farm eggs"})
    farm = {h["food_id"]: h for h in eggs["structuredContent"]["foods"]}[HELD_EGGS]
    assert (farm["calories"], farm["carbs_g"]) == (143, 0.7)
    assert "Happy Hens" not in json.dumps(eggs["structuredContent"])


async def _food_answer(food_id: str) -> dict[str, Any]:
    return (await call_tool(MEMBER, "get_food", {"food_id": food_id}))[
        "structuredContent"
    ]


async def test_a_usual_with_no_nutrients_beside_a_fallback_gives_way_to_it_for_numbers_factors_and_score(
    cheese: RealDb,
) -> None:
    got = await _food_answer(CHEESE)
    eff = got["effective"]
    # The numbers, the weight of an item (50 g, not the usual's 20) and the score are
    # the fallback's, as one food.
    assert (got["calories"], eff["calories"], eff["protein_g"]) == (410, 410, 25)
    assert eff["grams_per_each"] == 50
    cheddar = await _food_answer(CHEDDAR)
    assert cheddar["score"] is not None
    assert (got["score"], got["score_label"]) == (
        cheddar["score"],
        cheddar["score_label"],
    )
    # The usual product is still the food's usual: named, and giving its store and
    # the amount to buy.
    assert eff["product"]["id"] == TILLAMOOK
    assert (eff["usual_store_id"], eff["usual_amount"], eff["usual_unit"]) == (
        CHEESE_STORE,
        2,
        "each",
    )
    assert got["usual_product_id"] == TILLAMOOK


async def test_the_catalog_and_the_answer_agree_on_a_usual_beside_a_fallback(
    cheese: RealDb,
) -> None:
    got = await _food_answer(CHEESE)
    status, body = await _rest(cheese, "/api/v1/foods/food-rows")
    assert status == 200, body
    row = {r["id"]: r for r in body["foods"]}[CHEESE]
    for key in ("calories", "grams_per_each", "usual_store_id"):
        assert row["effective"][key] == got["effective"][key], key
    assert row["effective"]["product"]["id"] == TILLAMOOK
    assert (row["score"], row["score_label"]) == (got["score"], got["score_label"])
    # Both read the fallback, not the usual product that has no nutrients or quality.
    assert (row["effective"]["calories"], row["effective"]["grams_per_each"]) == (
        410,
        50,
    )
    assert row["score"] is not None


async def test_a_conversion_reads_the_factors_the_numbers_come_from(
    cheese: RealDb,
) -> None:
    converted = (
        await call_tool(
            MEMBER,
            "convert_quantity",
            {"amount": 1, "unit": "each", "to_unit": "g", "food_id": CHEESE},
        )
    )["structuredContent"]
    assert converted["ok"] is True
    assert converted["amount"] == 50
    used = converted["factors_used"]
    assert [(f["factor"], f["value"]) for f in used] == [("grams_per_each", 50)]
    # Read as the food's own factor: never the fallback's name or id, and not the
    # usual product's either.
    assert (used[0]["source"], used[0]["from_food_id"], used[0]["from_food_name"]) == (
        "food",
        CHEESE,
        "Cheese",
    )
    shown = json.dumps(converted)
    for named in ("Cheddar", CHEDDAR, "Tillamook", TILLAMOOK):
        assert named not in shown, named


async def test_a_conversion_reads_a_fallback_product_s_factor_under_the_food_s_name(
    held: RealDb,
) -> None:
    held.execute(
        "update public.foods set grams_per_each = 5 where id = %s", (HELD_QUAKER,)
    )
    converted = (
        await call_tool(
            MEMBER,
            "convert_quantity",
            {"amount": 3, "unit": "each", "to_unit": "g", "food_id": HELD_OATS},
        )
    )["structuredContent"]
    assert (converted["ok"], converted["amount"]) == (True, 15)
    used = converted["factors_used"][0]
    assert (used["from_food_id"], used["from_food_name"]) == (HELD_OATS, "Oats")
    assert "Quaker" not in json.dumps(converted)
    assert HELD_QUAKER not in json.dumps(converted)


async def test_a_conversion_reads_an_open_food_facts_fallback_s_serving_under_the_food_s_name(
    held: RealDb,
) -> None:
    converted = (
        await call_tool(
            MEMBER,
            "convert_quantity",
            {"amount": 2, "unit": "each", "to_unit": "g", "food_id": HELD_EGGS},
        )
    )["structuredContent"]
    assert (converted["ok"], converted["amount"]) == (True, 100)
    used = converted["factors_used"][0]
    assert (used["from_food_id"], used["from_food_name"]) == (HELD_EGGS, "Farm Eggs")
    shown = json.dumps(converted)
    for named in ("Free Range Eggs", "Happy Hens", EGG_CODE):
        assert named not in shown, named


async def test_a_conversion_is_what_it_was_for_a_food_with_no_stored_fallback(
    held: RealDb,
) -> None:
    # Eggs weighs an item 50 g itself and so does its usual product; the usual's
    # factor is the one used, named as the product, as before any fallback existed.
    converted = (
        await call_tool(
            MEMBER,
            "convert_quantity",
            {"amount": 2, "unit": "each", "to_unit": "g", "food_id": EGGS},
        )
    )["structuredContent"]
    assert (converted["ok"], converted["amount"]) == (True, 100)
    used = converted["factors_used"][0]
    assert (used["source"], used["from_food_id"]) == ("product", KIRKLAND)
    bare = (
        await call_tool(
            MEMBER,
            "convert_quantity",
            {"amount": 1, "unit": "each", "to_unit": "g", "food_id": HELD_BARE},
        )
    )["structuredContent"]
    assert bare["ok"] is False
    assert bare["reason"] == "missing_grams_per_each"


async def test_an_unreadable_stored_fallback_leaves_both_tools_answering(
    held: RealDb,
) -> None:
    held.execute(
        'update public.foods set fallback_off = (\'{"nutriments": '
        "{\"energy-kcal_100g\": ' || repeat('1', 5000) || '}}')::jsonb where id = %s",
        (HELD_EGGS,),
    )
    got = await call_tool(MEMBER, "get_food", {"food_id": HELD_EGGS})
    assert not got.get("isError")
    assert got["structuredContent"]["calories"] is None
    found = await call_tool(MEMBER, "search_food", {"query": "farm eggs"})
    assert not found.get("isError")
    hits = {h["food_id"]: h for h in found["structuredContent"]["foods"]}
    assert hits[HELD_EGGS]["calories"] is None
    oats = await call_tool(MEMBER, "get_food", {"food_id": HELD_OATS})
    assert oats["structuredContent"]["calories"] == 379


async def test_a_food_with_no_stored_fallback_reads_its_own_numbers_everywhere(
    held: RealDb,
) -> None:
    # Eggs has a usual product (Kirkland, 150) and numbers of its own (143): the two
    # readers that always answered the food's own columns still do.
    got = (await call_tool(MEMBER, "get_food", {"food_id": EGGS}))["structuredContent"]
    assert (got["calories"], got["effective"]["calories"]) == (143, 150)
    found = await call_tool(MEMBER, "search_food", {"query": "eggs"})
    hits = {h["food_id"]: h for h in found["structuredContent"]["foods"]}
    assert hits[EGGS]["calories"] == 143
    for food in (HELD_HALF, HELD_BARE, HELD_FOIL):
        bare = (await call_tool(MEMBER, "get_food", {"food_id": food}))[
            "structuredContent"
        ]
        assert bare["effective"]["calories"] == bare["calories"]


async def test_a_fallback_in_another_household_is_no_fallback(held: RealDb) -> None:
    before = (await call_tool(MEMBER, "get_food", {"food_id": HELD_OATS}))[
        "structuredContent"
    ]
    assert (before["calories"], before["effective"]["calories"]) == (379, 379)
    held.execute(
        "update public.foods set household_id = %s where id = %s",
        (OTHER_HOUSEHOLD_ID, HELD_QUAKER),
    )
    got = (await call_tool(MEMBER, "get_food", {"food_id": HELD_OATS}))[
        "structuredContent"
    ]
    assert (got["calories"], got["effective"]["calories"]) == (None, None)


async def test_a_merge_s_undo_puts_the_new_food_columns_back_too(
    held: RealDb,
) -> None:
    held.execute("update public.household_members set agents_can_delete = true")
    held.execute(
        "update public.foods set concept = 'oats', concept_source = 'person', "
        "ai_made = true, quick_logged = true where id = %s",
        (HELD_BARE,),
    )
    held.execute(
        "update public.foods set concept = 'cream', concept_source = 'name' "
        "where id = %s",
        (HELD_CREAM,),
    )
    before = held.rows(
        "select to_jsonb(t) - 'updated_at' from public.foods t order by id"
    )
    merged = await call_tool(
        OWNER, "merge_foods", {"keep_id": HELD_CREAM, "drop_id": HELD_BARE}
    )
    assert merged.get("isError") is not True, text(merged)
    kept = held.rows(
        "select concept, concept_source, fallback_off_code from public.foods "
        "where id = %s",
        (HELD_CREAM,),
    )
    assert kept == [("cream", "name", "0123456789029")]
    action = held.scalar(
        "select id::text from public.agent_actions where tool = 'merge_foods'"
    )
    undone = await undo_agent_action(HOUSEHOLD_ID, OWNER_ID, str(action))
    assert undone.status == "undone"
    after = held.rows(
        "select to_jsonb(t) - 'updated_at' from public.foods t order by id"
    )
    assert after == before
    assert held.rows(
        "select concept, concept_source, ai_made, quick_logged "
        "from public.foods where id = %s",
        (HELD_BARE,),
    ) == [("oats", "person", True, True)]
