"""``POST /api/v1/notices/notices/{code}/act``: the one-tap action of an open notice
(``actOnNotice``, the web's ``POST /notices/:code/act``), on twin databases.

One seeded kitchen, copied twice: TypeScript acts on one copy, the api on the other,
and both leave the same grocery lines and give the same answers. Eggs (2 left, below
6) and kitchen roll (1 left, below 2) are usuals running low; a recipe planned for
today needs 200 g of flour for two portions (100 g for the one serving planned), and
the only flour in the house is one bag, which cannot be counted in grams, so it is
added at the recipe's amount and flagged to check.
"""

import asyncio
import json
from pathlib import Path
from typing import Any

import psycopg
import pytest

from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.clock import PARITY_NOW_ENV
from foodable_api.domains.recipes import repository as recipes_repo
from tests.core.conftest import (
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OWNER_ID,
    auth_app,
    served,
)
from tests.domains.kitchen.conftest import (
    EGGS,
    FLOUR,
    FRIDGE,
    MILK,
    ROLL,
    Twins,
)
from tests.support.ts_server import run_ts, user_actor

NOW = "2026-11-30T12:00:00.000Z"
TODAY = "2026-11-30"
RECIPE = "00000000-0000-4000-8000-0a0000000a01"
FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"

TS_ACT = """
process.env.BUN_ENV = "test";
process.env.FOODABLE_PARITY_NOW = input.now;
const { liveFoodsStore } = await import(src + "/db/foods.ts");
const { liveFridgeStore } = await import(src + "/db/fridge.ts");
const { liveGroceryStore } = await import(src + "/db/grocery.ts");
const { liveNoticeDismissalsStore } = await import(src + "/db/notice-dismissals.ts");
const { liveRecipePlansStore, planTransaction } = await import(src + "/db/plans.ts");
const recipesDb = await import(src + "/db/recipes.ts");
const { liveRecipesStore, liveRecipeVariantsStore } = recipesDb;
const { householdClock } = await import(src + "/db/restock.ts");
const { liveSettingsStore } = await import(src + "/db/settings.ts");
const { liveWeighInStore } = await import(src + "/db/weigh-ins.ts");
const { actOnNotice } = await import(src + "/domain/notice-actions.ts");
const deps = {
    foods: liveFoodsStore(),
    fridge: liveFridgeStore(),
    recipes: liveRecipesStore(),
    dismissals: liveNoticeDismissalsStore(),
    grocery: liveGroceryStore(),
    plans: liveRecipePlansStore(),
    variants: liveRecipeVariantsStore(),
    weighIns: liveWeighInStore(),
    settings: liveSettingsStore(),
    transaction: planTransaction("plan-missing", input.householdId),
};
const out = [];
for (const [code, subjectId] of input.acts) {
    const clock = await householdClock(input.householdId);
    try {
        const r = await actOnNotice(deps, input.householdId, { code, subjectId }, clock);
        out.push(
            r.status === "gone"
                ? { status: "gone" }
                : { status: r.status, name: r.name, count: r.count, check_names: r.checkNames },
        );
    } catch (err) {
        out.push({ error: err.message });
    }
}
return out;
"""


def seed_actionable(url: str) -> None:
    """The same rows in each copy, with the same ids."""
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
        conn.execute(
            "insert into public.recipe_plans (household_id, recipe_id, date, slot, "
            "created_by) values (%s, %s, %s, 'dinner', %s)",
            (HOUSEHOLD_ID, RECIPE, TODAY, OWNER_ID),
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
def actionable(twins: Twins, monkeypatch: pytest.MonkeyPatch) -> Twins:
    monkeypatch.setenv(PARITY_NOW_ENV, NOW)
    seed_actionable(twins.mixed.owner_url)
    seed_actionable(twins.ts_owner_url)
    return twins


def ts_acts(twins: Twins, tmp_path: Path, acts: list[tuple[str, str]]) -> Any:
    return run_ts(
        twins.ts_owner_url,
        twins.ts_app_url,
        tmp_path,
        TS_ACT,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        now=NOW,
        acts=acts,
    )


async def api_acts(
    twins: Twins, acts: list[tuple[str, str]], user_id: str = OWNER_ID
) -> list[Any]:
    out: list[Any] = []
    async with served(auth_app(twins.mixed), twins.mixed) as client:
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


async def test_a_running_low_usual_goes_on_the_list_as_typescript_puts_it(
    actionable: Twins, tmp_path: Path
) -> None:
    """A food and a supply, each added once in the usual's store; a second tap on
    the same notice finds it gone (the usual is on the list now)."""
    acts = [
        ("grocery.running_low", EGGS),
        ("grocery.running_low", ROLL),
        ("grocery.running_low", EGGS),
    ]
    want = ts_acts(actionable, tmp_path, acts)
    assert want == [
        {"status": "added", "name": "Eggs", "count": 1, "check_names": []},
        {"status": "added", "name": "Kitchen roll", "count": 1, "check_names": []},
        {"status": "gone"},
    ]
    assert await api_acts(actionable, acts) == want
    lines = grocery_lines(actionable.ts_owner_url)
    assert [(r[3], r[8]) for r in lines] == [
        ("Eggs", "restock"),
        ("Kitchen roll", "restock"),
    ]
    assert grocery_lines(actionable.mixed.owner_url) == lines


async def test_what_a_plan_is_missing_goes_on_the_list_as_typescript_puts_it(
    actionable: Twins, tmp_path: Path
) -> None:
    """Only the food the notice names, at the recipe's amount when its stock
    cannot be counted (flagged to check); then the notice is gone."""
    acts = [
        ("plan.missing_ingredient", FLOUR),
        ("plan.missing_ingredient", FLOUR),
    ]
    want = ts_acts(actionable, tmp_path, acts)
    assert want == [
        {"status": "added", "name": "Flour", "count": 1, "check_names": ["Flour"]},
        {"status": "gone"},
    ]
    assert await api_acts(actionable, acts) == want
    lines = grocery_lines(actionable.ts_owner_url)
    assert [(r[3], r[4], r[5], r[8], r[9]) for r in lines] == [
        ("Flour", 100.0, "g", "plan", "Check what you have"),
    ]
    assert grocery_lines(actionable.mixed.owner_url) == lines


async def test_a_notice_that_is_gone_writes_nothing_in_either_server(
    actionable: Twins, tmp_path: Path
) -> None:
    """Not open (milk is no usual, eggs are no plan's), dismissed, or another
    household's food: ``gone``, and no line is written."""
    for url in (actionable.mixed.owner_url, actionable.ts_owner_url):
        with psycopg.connect(url, autocommit=True) as conn:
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
    want = ts_acts(actionable, tmp_path, acts)
    assert want == [{"status": "gone"}] * 4
    assert await api_acts(actionable, acts) == want
    assert grocery_lines(actionable.ts_owner_url) == []
    assert grocery_lines(actionable.mixed.owner_url) == []


async def test_a_supply_usual_with_no_usual_amount_is_refused_as_typescript_does(
    actionable: Twins, tmp_path: Path
) -> None:
    """``addGrocerySupply`` with no amount, no unit and no usual pair: "Enter a
    unit.", and nothing is written."""
    for url in (actionable.mixed.owner_url, actionable.ts_owner_url):
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(
                "update public.foods set usual_amount = null, usual_unit = null "
                "where id = %s",
                (ROLL,),
            )
    acts = [("grocery.running_low", ROLL)]
    assert ts_acts(actionable, tmp_path, acts) == [{"error": "Enter a unit."}]
    (refused,) = await api_acts(actionable, acts)
    assert (refused["status_code"], refused["code"], refused["detail"]) == (
        422,
        "invalid_input",
        "Enter a unit.",
    )
    assert grocery_lines(actionable.ts_owner_url) == []
    assert grocery_lines(actionable.mixed.owner_url) == []


async def test_a_code_with_no_action_or_no_household_is_refused(
    actionable: Twins,
) -> None:
    (weigh_in,) = await api_acts(actionable, [("nutrition.weigh_in_due", MEMBER_ID)])
    assert (weigh_in["status_code"], weigh_in["code"]) == (404, "not_found")
    (loner,) = await api_acts(actionable, [("grocery.running_low", EGGS)], LONER_ID)
    assert (loner["status_code"], loner["code"]) == (403, "no_household")
    assert grocery_lines(actionable.mixed.owner_url) == []


async def test_the_plan_add_waits_on_typescripts_plan_missing_lock(
    actionable: Twins,
) -> None:
    """The add runs under ``plan-missing:<household>``, the key and bigint TS's
    ``planTransaction`` takes (``tests/fixtures/advisory_locks.json``): while
    another session holds it, the api's add waits."""
    fixture = json.loads((FIXTURES / "advisory_locks.json").read_text())
    (entry,) = [e for e in fixture["hashed"] if e["key"].startswith("plan-missing:")]
    assert recipes_repo.plan_lock_key("plan-missing", HOUSEHOLD_ID) == entry["key"]
    with psycopg.connect(actionable.mixed.owner_url) as holder:
        holder.execute("select pg_advisory_xact_lock(%s::bigint)", (entry["hash"],))
        acting = asyncio.create_task(
            api_acts(actionable, [("plan.missing_ingredient", FLOUR)])
        )
        await asyncio.sleep(1)
        assert not acting.done()
        assert grocery_lines(actionable.mixed.owner_url) == []
        holder.commit()
    (done,) = await acting
    assert (done["status"], done["count"]) == ("added", 1)
