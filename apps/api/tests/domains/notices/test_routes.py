"""``POST /api/v1/notices/notices/{code}/act``: the one-tap action of an open notice
(``actOnNotice``, the web's ``POST /notices/:code/act``).

One seeded kitchen: eggs (2 left, below 6) and kitchen roll (1 left, below 2) are
usuals running low; a recipe meal pre-logged for today needs 200 g of flour for two
portions (100 g for the one portion eaten), and the only flour in the house is one
bag, which cannot be counted in grams, so it is added at the recipe's amount and
flagged to check. The answers below are the ones the TypeScript server gave for the
same kitchen (recorded at d3bb0311, when the recipe was planned instead of eaten).
"""

import asyncio
import json
from pathlib import Path
from typing import Any

import psycopg
import pytest

from foodable_api.core.actor import UserActor
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.clock import PARITY_NOW_ENV
from foodable_api.domains.recipes import repository as recipes_repo
from foodable_api.domains.recipes import service as recipes
from tests.core.conftest import (
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    served,
)
from tests.domains.kitchen.conftest import (
    EGGS,
    FLOUR,
    FRIDGE,
    MILK,
    ROLL,
)

NOW = "2026-11-30T12:00:00.000Z"
TODAY = "2026-11-30"
RECIPE = "00000000-0000-4000-8000-0a0000000a01"
FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"


def seed_actionable(url: str) -> None:
    """The household's usuals, stock and recipe, with fixed ids."""
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "update public.foods set restock_when_low = true, restock_low_level = 6 "
            "where id = %s",
            (EGGS,),
        )
        conn.execute(
            "update public.foods set restock_when_low = true, restock_low_level = 2, "
            "usual_amount = 4, usual_unit = 'each' where id = %s",
            (ROLL,),
        )
        conn.execute(
            "insert into public.fridge_items (household_id, location_id, kind, "
            "display_name, amount, unit, food_id) values "
            "(%(h)s, %(f)s, 'food', 'Eggs', 2, 'each', %(eggs)s), "
            "(%(h)s, %(f)s, 'supply', 'Kitchen roll', 1, 'each', %(roll)s), "
            "(%(h)s, %(f)s, 'food', 'Flour', 1, 'each', %(flour)s)",
            {
                "h": HOUSEHOLD_ID,
                "f": FRIDGE,
                "eggs": EGGS,
                "roll": ROLL,
                "flour": FLOUR,
            },
        )
        conn.execute(
            "insert into public.recipes (id, household_id, creator_id, name, "
            "yield_portions, verification) values (%s, %s, %s, 'Pancakes', 2, "
            "'verified')",
            (RECIPE, HOUSEHOLD_ID, OWNER_ID),
        )
        conn.execute(
            "insert into public.recipe_ingredients (household_id, recipe_id, kind, "
            "display_name, amount, unit, food_id) values "
            "(%s, %s, 'food', 'Flour', 200, 'g', %s)",
            (HOUSEHOLD_ID, RECIPE, FLOUR),
        )


def grocery_lines(url: str) -> list[tuple[Any, ...]]:
    """The household's lines as both servers must leave them: all but ids and times."""
    with psycopg.connect(url, autocommit=True) as conn:
        return conn.execute(
            "select store_id::text, section_id::text, kind, display_name, "
            "amount::float8, unit, food_id::text, checked, source, note, "
            "source_fridge_item_id is not null from public.grocery_lines "
            "where household_id = %s order by display_name, unit",
            (HOUSEHOLD_ID,),
        ).fetchall()


@pytest.fixture
async def actionable(kitchen: RealDb, monkeypatch: pytest.MonkeyPatch) -> RealDb:
    monkeypatch.setenv(PARITY_NOW_ENV, NOW)
    seed_actionable(kitchen.owner_url)
    # The owner eats one portion of the pancakes tonight.
    await recipes.log_recipe_for_people(
        UserActor(OWNER_ID, HOUSEHOLD_ID),
        HOUSEHOLD_ID,
        RECIPE,
        [recipes.MemberPortion(OWNER_ID, 1)],
        day=TODAY,
        meal_type="dinner",
    )
    return kitchen


async def api_acts(
    real: RealDb, acts: list[tuple[str, str]], user_id: str = OWNER_ID
) -> list[Any]:
    out: list[Any] = []
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", await create_session(user_id, None, None))
        for code, subject_id in acts:
            res = await client.post(
                f"/api/v1/notices/notices/{code}/act", json={"subject_id": subject_id}
            )
            body = res.json()
            if res.status_code != 200:
                out.append({"status_code": res.status_code, **body})
                continue
            out.append(
                {"status": "gone"} if body["status"] == "gone" else
                {k: body[k] for k in ("status", "name", "count", "check_names")}
            )  # fmt: skip
    return out


async def test_a_running_low_usual_goes_on_the_list(actionable: RealDb) -> None:
    """A food and a supply, each added once in the usual's store; a second tap on
    the same notice finds it gone (the usual is on the list now)."""
    acts = [
        ("grocery.running_low", EGGS),
        ("grocery.running_low", ROLL),
        ("grocery.running_low", EGGS),
    ]
    assert await api_acts(actionable, acts) == [
        {"status": "added", "name": "Eggs", "count": 1, "check_names": []},
        {"status": "added", "name": "Kitchen roll", "count": 1, "check_names": []},
        {"status": "gone"},
    ]
    lines = grocery_lines(actionable.owner_url)
    assert [(r[3], r[8]) for r in lines] == [
        ("Eggs", "restock"),
        ("Kitchen roll", "restock"),
    ]


async def test_what_a_pre_logged_meal_is_missing_goes_on_the_list(
    actionable: RealDb,
) -> None:
    """Only the food the notice names, at the recipe's amount when its stock
    cannot be counted (flagged to check); then the notice is gone."""
    acts = [
        ("plan.missing_ingredient", FLOUR),
        ("plan.missing_ingredient", FLOUR),
    ]
    assert await api_acts(actionable, acts) == [
        {"status": "added", "name": "Flour", "count": 1, "check_names": ["Flour"]},
        {"status": "gone"},
    ]
    lines = grocery_lines(actionable.owner_url)
    assert [(r[3], r[4], r[5], r[8], r[9]) for r in lines] == [
        ("Flour", 100.0, "g", "plan", "Check what you have"),
    ]


async def test_a_notice_that_is_gone_writes_nothing(actionable: RealDb) -> None:
    """Not open (milk is no usual, eggs are no meal's), dismissed, or another
    household's food: ``gone``, and no line is written."""
    with psycopg.connect(actionable.owner_url, autocommit=True) as conn:
        conn.execute(
            "insert into public.notice_dismissals (household_id, code, "
            "subject_kind, subject_id, related_key, dismissed_by) values "
            "(%s, 'grocery.running_low', 'food', %s, '', %s)",
            (HOUSEHOLD_ID, ROLL, OWNER_ID),
        )
    acts = [
        ("grocery.running_low", MILK),
        ("plan.missing_ingredient", EGGS),
        ("grocery.running_low", ROLL),
        ("grocery.running_low", "not-a-food"),
    ]
    assert await api_acts(actionable, acts) == [{"status": "gone"}] * 4
    assert grocery_lines(actionable.owner_url) == []


async def test_a_dismissed_missing_notice_is_gone_for_the_week(
    actionable: RealDb,
) -> None:
    """Dismissed under the week of today's Monday, the notice is not open to act on."""
    with psycopg.connect(actionable.owner_url, autocommit=True) as conn:
        conn.execute(
            "insert into public.notice_dismissals (household_id, code, "
            "subject_kind, subject_id, related_key, dismissed_by) values "
            "(%s, 'plan.missing_ingredient', 'food', %s, 'week:2026-11-30', %s)",
            (HOUSEHOLD_ID, FLOUR, OWNER_ID),
        )
    assert await api_acts(actionable, [("plan.missing_ingredient", FLOUR)]) == [
        {"status": "gone"}
    ]
    assert grocery_lines(actionable.owner_url) == []


async def test_a_supply_usual_with_no_usual_amount_is_refused(
    actionable: RealDb,
) -> None:
    """``addGrocerySupply`` with no amount, no unit and no usual pair: "Enter a
    unit.", and nothing is written."""
    with psycopg.connect(actionable.owner_url, autocommit=True) as conn:
        conn.execute(
            "update public.foods set usual_amount = null, usual_unit = null "
            "where id = %s",
            (ROLL,),
        )
    (refused,) = await api_acts(actionable, [("grocery.running_low", ROLL)])
    assert (refused["status_code"], refused["code"], refused["detail"]) == (
        422,
        "invalid_input",
        "Enter a unit.",
    )
    assert grocery_lines(actionable.owner_url) == []


async def test_a_code_with_no_action_or_no_household_is_refused(
    actionable: RealDb,
) -> None:
    (weigh_in,) = await api_acts(actionable, [("nutrition.weigh_in_due", MEMBER_ID)])
    assert (weigh_in["status_code"], weigh_in["code"]) == (404, "not_found")
    (loner,) = await api_acts(actionable, [("grocery.running_low", EGGS)], LONER_ID)
    assert (loner["status_code"], loner["code"]) == (403, "no_household")
    assert grocery_lines(actionable.owner_url) == []


async def test_the_missing_add_waits_on_the_households_plan_missing_lock(
    actionable: RealDb,
) -> None:
    """The add runs under ``plan-missing:<household>``, the key and bigint the TS
    server took (``tests/fixtures/advisory_locks.json``): while another session holds
    it, the add waits."""
    fixture = json.loads((FIXTURES / "advisory_locks.json").read_text())
    (entry,) = [e for e in fixture["hashed"] if e["key"].startswith("plan-missing:")]
    assert recipes_repo.plan_lock_key("plan-missing", HOUSEHOLD_ID) == entry["key"]
    with psycopg.connect(actionable.owner_url) as holder:
        holder.execute("select pg_advisory_xact_lock(%s::bigint)", (entry["hash"],))
        acting = asyncio.create_task(
            api_acts(actionable, [("plan.missing_ingredient", FLOUR)])
        )
        await asyncio.sleep(1)
        assert not acting.done()
        assert grocery_lines(actionable.owner_url) == []
        holder.commit()
    (done,) = await acting
    assert (done["status"], done["count"]) == ("added", 1)
