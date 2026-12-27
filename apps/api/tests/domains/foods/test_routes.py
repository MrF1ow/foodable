"""``/api/v1/foods``: the catalog, product scores and Usuals, for each kind of
signed-in person (limit and cursor on lists, writes return the resource)."""

import asyncio
import contextvars
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import psycopg
import pytest

from foodable_api.core import food_source, recipe_follow
from foodable_api.core.actor import UserActor
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.db import run
from foodable_api.domains.foods import service
from foodable_api.domains.foods.repository import FoodsStore
from foodable_api.domains.kitchen import service as kitchen_service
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
    seed_household,
    served,
)
from tests.domains.foods.conftest import (
    CHEDDAR,
    CHEESE,
    COLA,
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
    call_tool,
    cheese,
    held,
    seed_macro_foods,
    set_strict_macros,
    table_state,
)
from tests.domains.kitchen.conftest import EGGS as K_EGGS
from tests.domains.kitchen.conftest import (
    FLOUR,
    FRIDGE,
    PANTRY,
    SECOND_STORE,
    STORE,
    kitchen,
    race_pair,
    race_pairs,
)
from tests.domains.kitchen.conftest import MILK as K_MILK

__all__ = ["cheese", "held", "kitchen"]


async def call(
    real: RealDb, user_id: str, method: str, path: str, body: Any = None
) -> Any:
    token = await create_session(user_id, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, path, json=body)


@pytest.mark.parametrize("person", [OWNER_ID, ADMIN_ID, MEMBER_ID], ids=["owner", "admin", "member"])  # fmt: skip
async def test_every_member_reads_the_catalog_a_page_at_a_time(
    seeded: RealDb, person: str
) -> None:
    first = await call(seeded, person, "GET", "/api/v1/foods/foods?limit=2")
    assert first.status_code == 200, first.text
    page = first.json()
    assert len(page["foods"]) == 2
    rest = await call(
        seeded,
        person,
        "GET",
        f"/api/v1/foods/foods?limit=10&cursor={page['next_cursor']}",
    )
    names = [f["name"] for f in page["foods"] + rest.json()["foods"]]
    assert sorted(names) == ["Eggs", "Kirkland Large Eggs", "Large Eggs", "Milk"]
    assert rest.json()["next_cursor"] is None


async def test_a_person_with_no_household_is_refused(seeded: RealDb) -> None:
    for path in (
        "/api/v1/foods/foods",
        f"/api/v1/foods/foods/{EGGS}",
        "/api/v1/foods/usuals",
    ):
        res = await call(seeded, LONER_ID, "GET", path)
        assert res.status_code == 403
        assert res.json()["code"] == "no_household"


async def test_another_household_gets_not_found_for_this_one_s_food(
    seeded: RealDb,
) -> None:
    res = await call(seeded, OTHER_OWNER_ID, "GET", f"/api/v1/foods/foods/{EGGS}")
    assert res.status_code == 404
    own = await call(seeded, OTHER_OWNER_ID, "GET", f"/api/v1/foods/foods/{ELSEWHERE}")
    assert own.json()["name"] == "Rice"
    listed = await call(seeded, OTHER_OWNER_ID, "GET", "/api/v1/foods/foods")
    assert [f["name"] for f in listed.json()["foods"]] == ["Rice"]


async def test_a_bad_cursor_is_invalid_input(seeded: RealDb) -> None:
    res = await call(seeded, OWNER_ID, "GET", "/api/v1/foods/foods?cursor=nope")
    assert res.status_code == 422


async def test_the_score_is_the_viewer_s_and_checks_every_member(
    seeded: RealDb,
) -> None:
    res = await call(seeded, MEMBER_ID, "GET", f"/api/v1/foods/foods/{EGGS}/score")
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["found"], body["preset"], body["label"]) == (
        True,
        "balanced",
        "not_enough_data",
    )
    assert [c["name"] for c in body["checks"]] == ["Ada", "Max", "Olive"]
    off = await call(seeded, MEMBER_ID, "GET", f"/api/v1/foods/barcodes/{COLA}/score")
    assert off.json()["product"]["name"] == "Sparkling Cola"
    assert off.json()["score"] is not None
    bad = await call(seeded, MEMBER_ID, "GET", "/api/v1/foods/barcodes/12/score")
    assert bad.status_code == 422


async def test_setting_the_usual_product_returns_the_food(seeded: RealDb) -> None:
    res = await call(
        seeded, MEMBER_ID, "PUT", f"/api/v1/foods/foods/{EGGS}/usual-product",
        {"product_id": None},
    )  # fmt: skip
    assert res.status_code == 200, res.text
    assert res.json()["usual_product_id"] is None
    again = await call(
        seeded, MEMBER_ID, "PUT", f"/api/v1/foods/foods/{EGGS}/usual-product",
        {"product_id": KIRKLAND},
    )  # fmt: skip
    assert again.json()["usual_product_id"] == KIRKLAND
    wrong = await call(
        seeded, MEMBER_ID, "PUT", f"/api/v1/foods/foods/{EGGS}/usual-product",
        {"product_id": EGGS},
    )  # fmt: skip
    assert wrong.status_code == 422


async def test_the_usual_sheet_saves_the_weights_only_when_sent(
    seeded: RealDb,
) -> None:
    path = f"/api/v1/foods/foods/{EGGS}/usual-product"
    set_ = await call(
        seeded, MEMBER_ID, "PUT", path,
        {"product_id": KIRKLAND, "grams_per_each": 50, "grams_per_ml": 1.03},
    )  # fmt: skip
    assert set_.status_code == 200, set_.text
    weights = "select grams_per_each::float8, grams_per_ml::float8 from public.foods where id = %s"
    assert seeded.rows(weights, (EGGS,)) == [(50.0, 1.03)]
    kept = await call(seeded, MEMBER_ID, "PUT", path, {"product_id": KIRKLAND})
    assert kept.status_code == 200, kept.text
    assert seeded.rows(weights, (EGGS,)) == [(50.0, 1.03)]
    cleared = await call(
        seeded, MEMBER_ID, "PUT", path,
        {"product_id": KIRKLAND, "grams_per_each": None, "grams_per_ml": None},
    )  # fmt: skip
    assert cleared.status_code == 200, cleared.text
    assert seeded.rows(weights, (EGGS,)) == [(None, None)]
    zero = await call(
        seeded, MEMBER_ID, "PUT", path, {"product_id": None, "grams_per_ml": 0}
    )
    assert zero.status_code == 422
    assert zero.json()["detail"] == (
        "Grams per item and grams per millilitre must be greater than zero."
    )
    # Refused as a whole: the usual product stays.
    assert seeded.rows(
        "select usual_product_id::text from public.foods where id = %s", (EGGS,)
    ) == [(KIRKLAND,)]


def _family(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select name, generic_food_id::text, usual_product_id::text, created_by::text"
        " from public.foods where household_id = %s order by name",
        (HOUSEHOLD_ID,),
    )


async def test_a_usual_gets_products_picked_typed_and_taken_off(
    seeded: RealDb,
) -> None:
    base = "/api/v1/foods/foods"
    # Milk has no products: the first one picked becomes its usual.
    picked = await call(
        seeded, MEMBER_ID, "POST", f"{base}/{MILK}/products",
        {"product_id": LARGE_EGGS},
    )  # fmt: skip
    assert picked.status_code == 201, picked.text
    assert picked.json() == {"product_id": LARGE_EGGS, "made_usual": True}
    nothing = await call(seeded, MEMBER_ID, "POST", f"{base}/{EGGS}/products", {})
    assert nothing.status_code == 422
    assert nothing.json()["detail"] == "Pick a food or scan a barcode."
    nested = await call(
        seeded, MEMBER_ID, "POST", f"{base}/{KIRKLAND}/products",
        {"product_id": MILK},
    )  # fmt: skip
    assert nested.json()["detail"] == "That food is a product of another food."
    # Typed by hand under Eggs, which has a usual already: not made the usual.
    typed = await call(
        seeded, MEMBER_ID, "POST", f"{base}/{EGGS}/products",
        {"new_product": {"name": " Farm eggs ", "brand": "Hill", "calories": 140,
                         "allergens": ["eggs"]}},
    )  # fmt: skip
    assert typed.status_code == 201, typed.text
    assert typed.json()["made_usual"] is False
    blank = await call(
        seeded, MEMBER_ID, "POST", f"{base}/{EGGS}/products",
        {"new_product": {"name": " "}},
    )  # fmt: skip
    assert blank.json()["detail"] == "Enter a food name."
    farm = typed.json()["product_id"]
    assert (
        "Farm eggs", EGGS, None, None
    ) in _family(seeded)  # fmt: skip
    wrong = await call(seeded, MEMBER_ID, "DELETE", f"{base}/{MILK}/products/{farm}")
    assert wrong.status_code == 422
    assert wrong.json()["detail"] == "That product is not on this food's list."
    off = await call(seeded, MEMBER_ID, "DELETE", f"{base}/{EGGS}/products/{KIRKLAND}")
    assert off.status_code == 204, off.text
    assert _family(seeded) == [
        ("Eggs", None, None, None),
        ("Farm eggs", EGGS, None, None),
        ("Kirkland Large Eggs", None, None, None),
        ("Large Eggs", MILK, None, None),
        ("Milk", None, LARGE_EGGS, None),
    ]


async def test_a_scanned_product_becomes_a_usual_under_its_plain_food(
    seeded: RealDb,
) -> None:
    bad = await call(
        seeded, MEMBER_ID, "POST", "/api/v1/foods/scans", {"barcode": "12"}
    )
    assert bad.status_code == 200, bad.text
    assert bad.json()["kind"] == "invalid"
    scan = await call(
        seeded, MEMBER_ID, "POST", "/api/v1/foods/scans", {"barcode": COLA}
    )
    assert scan.status_code == 200, scan.text
    assert scan.json()["kind"] == "found"
    product = scan.json()["product_id"]
    unnamed = await call(
        seeded, MEMBER_ID, "POST", "/api/v1/foods/usuals",
        {"from_product": {"product_id": product, "new_food": True}},
    )  # fmt: skip
    assert unnamed.status_code == 422
    assert (unnamed.json()["detail"], unnamed.json()["field"]) == (
        "Name the new food.",
        "food",
    )
    added = await call(
        seeded, MEMBER_ID, "POST", "/api/v1/foods/usuals",
        {"from_product": {"product_id": product, "new_food": True,
                          "new_food_name": "  Cola  "}},
    )  # fmt: skip
    assert added.status_code == 201, added.text
    cola = added.json()["food_id"]
    assert seeded.rows(
        "select f.name, f.usual_product_id::text, f.created_by::text,"
        " p.generic_food_id::text from public.foods f, public.foods p"
        " where f.id = %s and p.id = %s",
        (cola, product),
    ) == [("Cola", product, MEMBER_ID, cola)]


async def test_a_usual_typed_by_hand_converts_a_serving_to_per_100(
    seeded: RealDb,
) -> None:
    entry = {
        "name": "Oat  milk", "basis": "per_serving", "serving_amount": "250",
        "serving_unit": "ml", "calories": "120", "protein_g": "3", "carbs_g": "16",
        "fat_g": "5", "barcode": "96385074",
    }  # fmt: skip
    missing = await call(
        seeded, MEMBER_ID, "POST", "/api/v1/foods/usuals",
        {"by_hand": {**entry, "calories": " "}},
    )  # fmt: skip
    assert (missing.json()["detail"], missing.json()["field"]) == (
        "Enter the calories.",
        "calories",
    )
    made = await call(
        seeded, MEMBER_ID, "POST", "/api/v1/foods/usuals", {"by_hand": entry}
    )
    assert made.status_code == 201, made.text
    oat = made.json()["food_id"]
    assert seeded.rows(
        "select name, nutrition_basis, calories::float8, protein_g::float8,"
        " serving_label, usual_added_at is not null from public.foods"
        " where id = %s",
        (oat,),
    ) == [("Oat milk", "100ml", 48.0, 1.2, "250 ml", True)]
    assert (
        seeded.scalar(
            "select food_id::text from public.food_barcodes where barcode = '96385074'"
        )
        == oat
    )
    clash = await call(
        seeded, MEMBER_ID, "POST", "/api/v1/foods/usuals",
        {"by_hand": {**entry, "name": "Milk", "basis": "per_100ml", "barcode": None}},
    )  # fmt: skip
    assert clash.status_code == 422
    assert clash.json()["field"] is None
    assert clash.json()["detail"].startswith(
        "Milk is already in your foods with different nutrition."
    )


async def test_a_type_it_that_loses_the_name_race_reuses_the_food_the_other_made(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry: dict[str, Any] = {
        "name": "Oat milk", "basis": "per_100ml", "calories": "45",
        "protein_g": "1", "carbs_g": "6", "fat_g": "1.5",
    }  # fmt: skip
    lookup = service.find_plain_food_by_name
    outside = contextvars.copy_context()  # the other submit's own transaction
    raced: list[str] = []

    async def other_submit() -> service.Food:
        async with run(UserActor(OWNER_ID, HOUSEHOLD_ID)) as tx:
            return await service.add_usual_by_hand(
                FoodsStore(tx),
                HOUSEHOLD_ID,
                service.ByHand(
                    **entry, serving_amount=None, serving_unit=None, barcode=None,
                    purchase=None, created_by=OWNER_ID,
                ),
                None,
            )  # fmt: skip

    async def other_submit_first(*args: Any, **kwargs: Any) -> Any:
        if not raced:
            # The other submit of the same name commits between this one's
            # lookup and its insert, which then loses the name key.
            raced.append("raced")
            other = await asyncio.create_task(other_submit(), context=outside)
            raced.append(other.id)
            return None
        return await lookup(*args, **kwargs)

    monkeypatch.setattr(service, "find_plain_food_by_name", other_submit_first)
    made = await call(
        seeded, MEMBER_ID, "POST", "/api/v1/foods/usuals", {"by_hand": entry}
    )
    assert made.status_code == 201, made.text
    assert made.json()["food_id"] == raced[1]
    assert seeded.rows(
        "select id::text, usual_added_at is not null from public.foods"
        " where household_id = %s and name = 'Oat milk'",
        (HOUSEHOLD_ID,),
    ) == [(raced[1], True)]


async def test_removing_a_usual_takes_its_products_off(seeded: RealDb) -> None:
    res = await call(seeded, MEMBER_ID, "DELETE", f"/api/v1/foods/usuals/{EGGS}")
    assert res.status_code == 204, res.text
    assert seeded.rows(
        "select usual_product_id::text from public.foods where id = %s", (EGGS,)
    ) == [(None,)]
    assert seeded.rows(
        "select generic_food_id::text from public.foods where id = %s", (KIRKLAND,)
    ) == [(None,)]
    again = await call(seeded, MEMBER_ID, "DELETE", f"/api/v1/foods/usuals/{EGGS}")
    assert again.status_code == 204


def _schedule(real: RealDb, food_id: str) -> list[tuple[Any, ...]]:
    return real.rows(
        "select restock_schedule, restock_every_weeks, restock_paused,"
        " restock_low_level::float8 from public.foods where id = %s",
        (food_id,),
    )


async def test_the_restock_sheet_saves_the_whole_schedule(seeded: RealDb) -> None:
    path = f"/api/v1/foods/foods/{EGGS}/restock-schedule"
    weekly = {
        "restock_schedule": "every_n_weeks",
        "restock_every_weeks": "3",
        "restock_paused": True,
        "restock_low_level": "2",
    }
    res = await call(seeded, MEMBER_ID, "PUT", path, weekly)
    assert res.status_code == 200, res.text
    assert _schedule(seeded, EGGS) == [("every_n_weeks", 3, True, 2.0)]
    # A schedule without weeks drops them; a blank low level is the default.
    monthly = {"restock_schedule": "monthly", "restock_every_weeks": None,
               "restock_paused": False, "restock_low_level": ""}  # fmt: skip
    res = await call(seeded, MEMBER_ID, "PUT", path, monthly)
    assert res.status_code == 200, res.text
    assert _schedule(seeded, EGGS) == [("monthly", None, False, None)]
    refusals = [
        ({"restock_schedule": "daily"},
         "Pick weekly, every N weeks, monthly, or no schedule."),
        ({"restock_schedule": "every_n_weeks", "restock_every_weeks": ""},
         "Enter how many weeks between restocks."),
        ({"restock_schedule": "every_n_weeks", "restock_every_weeks": "105"},
         "Enter a whole number of weeks from 1 to 104."),
        ({"restock_schedule": "", "restock_low_level": "-1"},
         "The low level must be zero or more."),
    ]  # fmt: skip
    for body, message in refusals:
        refused = await call(seeded, MEMBER_ID, "PUT", path, body)
        assert refused.status_code == 422, body
        assert refused.json()["detail"] == message
    product = await call(
        seeded, MEMBER_ID, "PUT",
        f"/api/v1/foods/foods/{KIRKLAND}/restock-schedule", monthly,
    )  # fmt: skip
    assert product.json()["detail"] == "That food is a product of another food."
    assert _schedule(seeded, EGGS) == [("monthly", None, False, None)]


def _food(real: RealDb, food_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select name, brand, calories::float8, archived_at is not null,"
        " generic_food_id::text, usual_product_id::text"
        " from public.foods where id = %s",
        (food_id,),
    )[0]


@pytest.mark.parametrize("strict", [False, True])
async def test_filling_what_a_drink_lacks_in_the_saved_edit_keeps_its_basis_flag_on_or_off(
    seeded: RealDb, strict: bool
) -> None:
    set_strict_macros(seeded, strict)
    seeded.execute(
        "update public.foods set calories = 45, protein_g = null, carbs_g = null, "
        "fat_g = null, nutrition_basis = '100ml' where id = %s",
        (LARGE_EGGS,),
    )
    res = await call(
        seeded,
        MEMBER_ID,
        "PATCH",
        f"/api/v1/foods/foods/{LARGE_EGGS}",
        {"protein_g": 0.5, "carbs_g": 10.4, "fat_g": 0.1},
    )
    assert res.status_code == 200, res.text
    assert seeded.rows(
        "select calories::float8, protein_g::float8, carbs_g::float8, fat_g::float8, "
        "nutrition_basis from public.foods where id = %s",
        (LARGE_EGGS,),
    ) == [(45.0, 0.5, 10.4, 0.1, "100ml")]


async def test_the_saved_edit_changes_only_what_it_sends(seeded: RealDb) -> None:
    path = f"/api/v1/foods/foods/{LARGE_EGGS}"
    nothing = await call(seeded, MEMBER_ID, "PATCH", path, {})
    assert nothing.status_code == 200, nothing.text
    assert _food(seeded, LARGE_EGGS) == ("Large Eggs", None, None, False, None, None)
    edit = {"name": " Big eggs ", "brand": "Hill", "calories": 150,
            "aliases": ["jumbo eggs"], "generic_food_id": EGGS}  # fmt: skip
    res = await call(seeded, MEMBER_ID, "PATCH", path, edit)
    assert res.status_code == 200, res.text
    assert _food(seeded, LARGE_EGGS) == ("Big eggs", "Hill", 150.0, False, EGGS, None)
    assert seeded.rows(
        "select alias from public.food_aliases where food_id = %s", (LARGE_EGGS,)
    ) == [("jumbo eggs",)]
    taken = await call(seeded, MEMBER_ID, "PATCH", path, {"name": "Milk", "brand": ""})
    assert taken.status_code == 422
    assert taken.json()["detail"] == "That food already exists."
    # Refused as a whole: the link sent with it is not made either.
    usual = await call(
        seeded, MEMBER_ID, "PATCH", f"/api/v1/foods/foods/{EGGS}",
        {"usual_product_id": LARGE_EGGS, "calories": -1},
    )  # fmt: skip
    assert usual.json()["detail"] == "Nutrition values cannot be negative."
    assert _food(seeded, EGGS)[5] == KIRKLAND
    archived = await call(seeded, MEMBER_ID, "PATCH", path, {"archived": True})
    assert archived.status_code == 200, archived.text
    assert _food(seeded, LARGE_EGGS)[3] is True
    gone = await call(
        seeded, MEMBER_ID, "PATCH", f"/api/v1/foods/foods/{ELSEWHERE}", {}
    )
    assert gone.status_code == 404


async def test_two_saved_foods_merge_into_the_one_kept(seeded: RealDb) -> None:
    same = await call(
        seeded, MEMBER_ID, "POST", "/api/v1/foods/merges",
        {"keep_id": MILK, "drop_id": MILK},
    )  # fmt: skip
    assert same.status_code == 422
    assert same.json()["detail"] == "Pick two different foods to merge."
    res = await call(
        seeded, MEMBER_ID, "POST", "/api/v1/foods/merges",
        {"keep_id": MILK, "drop_id": LARGE_EGGS},
    )  # fmt: skip
    assert res.status_code == 200, res.text
    assert res.json()["id"] == MILK
    assert _food(seeded, LARGE_EGGS)[3] is True
    assert seeded.rows(
        "select alias from public.food_aliases where food_id = %s", (MILK,)
    ) == [("large eggs",)]


async def test_matches_and_usuals_read_like_their_tools(seeded: RealDb) -> None:
    matches = await call(seeded, OWNER_ID, "GET", "/api/v1/foods/matches?q=eggs")
    # The household's own foods. "eggs" is not a product in the canned copy.
    assert [(f["name"], f.get("food_id")) for f in matches.json()["foods"]] == [
        ("Eggs", EGGS),
        ("Large Eggs", LARGE_EGGS),
        ("Kirkland Large Eggs", KIRKLAND),
    ]
    cola = await call(seeded, OWNER_ID, "GET", "/api/v1/foods/matches?q=cola")
    assert ("Sparkling Cola", None) in [
        (f["name"], f.get("food_id")) for f in cola.json()["foods"]
    ]
    empty = await call(seeded, OWNER_ID, "GET", "/api/v1/foods/matches?q=%20")
    assert empty.json() == {"foods": []}
    usuals = await call(seeded, OWNER_ID, "GET", "/api/v1/foods/usuals")
    assert [u["name"] for u in usuals.json()["usuals"]] == ["Eggs"]


async def test_matches_rank_the_copy_and_keep_the_household_food_first(
    seeded: RealDb,
) -> None:
    """A household food stays ahead of a copy hit. The copy ranks by the words,
    so a product whose name does not match is left out."""
    seeded.execute(
        "insert into public.foods (household_id, kind, name, normalized_name) "
        "values (%s, 'food', 'Hazelnut', 'hazelnut')",
        (HOUSEHOLD_ID,),
    )
    res = await call(seeded, OWNER_ID, "GET", "/api/v1/foods/matches?q=hazelnut")
    assert res.status_code == 200, res.text
    assert [f["name"] for f in res.json()["foods"]] == ["Hazelnut", "Hazelnut Spread"]


async def test_a_product_id_that_is_not_a_uuid_is_invalid_input(
    seeded: RealDb,
) -> None:
    res = await call(
        seeded, MEMBER_ID, "PUT", f"/api/v1/foods/foods/{EGGS}/usual-product",
        {"product_id": "nope"},
    )  # fmt: skip
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "invalid_input"
    assert [e["path"] for e in res.json()["errors"]] == ["body.product_id"]


NOWHERE = "00000000-0000-4000-8000-0f00000000ff"
COLA_FOOD = "00000000-0000-4000-8000-0f00000000c0"


@pytest.mark.parametrize("food", [NOWHERE, LARGE_EGGS, ELSEWHERE], ids=["unknown", "archived", "other-household"])  # fmt: skip
async def test_a_food_that_is_not_the_household_s_live_food_is_not_found_everywhere(
    seeded: RealDb, food: str
) -> None:
    seeded.execute(
        "update public.foods set archived_at = now() where id = %s", (LARGE_EGGS,)
    )
    for method, path, body in (
        ("GET", f"/api/v1/foods/foods/{food}", None),
        ("GET", f"/api/v1/foods/foods/{food}/score", None),
        ("PUT", f"/api/v1/foods/foods/{food}/usual-product", {"product_id": None}),
        ("PUT", f"/api/v1/foods/foods/{food}/usual-product", {"product_id": KIRKLAND}),
    ):
        res = await call(seeded, OWNER_ID, method, path, body)
        assert (res.status_code, res.json()["code"]) == (404, "not_found"), (
            method,
            path,
            res.text,
        )


async def test_a_copy_that_is_not_ready_is_a_declared_lookup_failure(
    seeded: RealDb,
) -> None:
    seeded.execute("update public.off_sync_state set ready = false where id = 1")
    res = await call(seeded, MEMBER_ID, "GET", f"/api/v1/foods/barcodes/{COLA}/score")
    assert res.status_code == 502, res.text
    assert res.headers["content-type"] == "application/problem+json"
    assert (res.json()["code"], res.json()["detail"]) == (
        "lookup_failed",
        food_source.STILL_LOADING,
    )
    # Name search and a household food's score answer without the copy.
    matches = await call(seeded, MEMBER_ID, "GET", "/api/v1/foods/matches?q=eggs")
    assert matches.status_code == 200, matches.text
    assert [f["name"] for f in matches.json()["foods"]] == [
        "Eggs",
        "Large Eggs",
        "Kirkland Large Eggs",
    ]
    score = await call(seeded, MEMBER_ID, "GET", f"/api/v1/foods/foods/{EGGS}/score")
    assert score.status_code == 200, score.text


async def test_a_copy_that_cannot_be_read_is_a_lookup_failure_with_its_own_words(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.support.off_fixtures import copy_locked

    monkeypatch.setattr(food_source, "LOOKUP_TIMEOUT_MS", 200)
    with copy_locked(seeded.owner_url):
        res = await call(
            seeded, MEMBER_ID, "GET", f"/api/v1/foods/barcodes/{COLA}/score"
        )
        opened = await call(
            seeded, MEMBER_ID, "POST", "/api/v1/foods/barcode-opens", {"barcode": COLA}
        )
    assert res.status_code == 502, res.text
    assert (res.json()["code"], res.json()["detail"]) == (
        "lookup_failed",
        food_source.READ_FAILED,
    )
    assert opened.json()["outcome"] == "lookup_failed"
    assert opened.json()["error"] == food_source.READ_FAILED


@pytest.mark.parametrize("food", [EGGS, KIRKLAND, COLA_FOOD], ids=["plain", "usual-product", "quality"])  # fmt: skip
async def test_a_food_reads_through_its_typed_model_with_nothing_dropped(
    seeded: RealDb, food: str
) -> None:
    seeded.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "nutriscore_grade, nova_group, additives_tags, labels_tags, "
        "off_quality_fetched_at) values (%s, %s, 'food', 'Cola', 'cola', 'e', 4, "
        "'{en:e330,en:e150d}', '{}', '2026-11-30T10:00:00.000Z')",
        (COLA_FOOD, HOUSEHOLD_ID),
    )
    res = await call(seeded, MEMBER_ID, "GET", f"/api/v1/foods/foods/{food}")
    assert res.status_code == 200, res.text
    async with run(UserActor(MEMBER_ID, HOUSEHOLD_ID)) as tx:
        weights = (
            await service.resolved_score_settings(tx, HOUSEHOLD_ID, MEMBER_ID)
        ).weights
        payload = await service.get_food_payload(
            FoodsStore(tx), HOUSEHOLD_ID, food, set(), weights
        )
    assert res.json() == json.loads(json.dumps(payload))


async def test_the_usual_product_sheet_saves_store_amount_and_when_low_at_once(
    seeded: RealDb,
) -> None:
    """The Usuals edit sheet posts the product with the usual store, amount and
    "Add when it runs low"; one request saves them all (a key left out is kept).
    The store and amount go on the product, the switch on the plain food."""
    store_id = "00000000-0000-4000-8000-070000000001"
    seeded.execute(
        "insert into public.grocery_stores (id, household_id, name, sort_order) "
        "values (%s, %s, 'Costco', 0)",
        (store_id, HOUSEHOLD_ID),
    )
    path = f"/api/v1/foods/foods/{EGGS}/usual-product"
    res = await call(
        seeded, MEMBER_ID, "PUT", path,
        {"product_id": KIRKLAND, "usual_store_id": store_id,
         "usual_amount": {"amount": 24, "unit": "each"}, "restock_when_low": True},
    )  # fmt: skip
    assert res.status_code == 200, res.text
    assert res.json()["usual_product_id"] == KIRKLAND
    product = await call(seeded, MEMBER_ID, "GET", f"/api/v1/foods/foods/{KIRKLAND}")
    body = product.json()
    assert (body["usual_store_id"], body["usual_amount"], body["usual_unit"]) == (
        store_id, 24, "each")  # fmt: skip
    assert seeded.scalar(
        "select restock_when_low from public.foods where id = %s", (EGGS,)
    )
    # Only the product: the rest stays as it was.
    await call(seeded, MEMBER_ID, "PUT", path, {"product_id": KIRKLAND})
    assert (
        seeded.scalar(
            "select usual_store_id::text from public.foods where id = %s", (KIRKLAND,)
        )
        == store_id
    )
    assert seeded.scalar(
        "select restock_when_low from public.foods where id = %s", (EGGS,)
    )
    await call(
        seeded, MEMBER_ID, "PUT", path,
        {"product_id": KIRKLAND, "usual_store_id": None, "restock_when_low": False},
    )  # fmt: skip
    assert (
        seeded.scalar(
            "select usual_store_id from public.foods where id = %s", (KIRKLAND,)
        )
        is None
    )
    assert not seeded.scalar(
        "select restock_when_low from public.foods where id = %s", (EGGS,)
    )
    unknown = await call(
        seeded, MEMBER_ID, "PUT", path,
        {"product_id": KIRKLAND, "usual_store_id": "nope", "restock_when_low": True},
    )  # fmt: skip
    assert (unknown.status_code, unknown.json()["detail"]) == (422, "Unknown store.")
    # A refused request writes nothing.
    assert not seeded.scalar(
        "select restock_when_low from public.foods where id = %s", (EGGS,)
    )


# ---- the web's product page, barcode pages, Possible duplicates, Saved bulk

WHOLE_MILK = "00000000-0000-4000-8000-0f0000000005"
UNKNOWN = "00000000-0000-4000-8000-0f00000000ff"


async def test_the_product_page_reads_the_food_its_plain_food_and_its_score(
    seeded: RealDb,
) -> None:
    seeded.execute(
        "update public.foods set nutriscore_grade = 'a', nova_group = 1, "
        "ecoscore_grade = 'b', traces_tags = array['en:peanuts'], "
        "off_quality_fetched_at = now() where id = %s",
        (KIRKLAND,),
    )
    seeded.execute(
        "insert into public.member_allergens (household_id, user_id, allergen) "
        "values (%s, %s, 'peanut')",
        (HOUSEHOLD_ID, ADMIN_ID),
    )
    seeded.execute(
        "insert into public.food_barcodes (household_id, barcode, food_id) "
        "values (%s, '0012345678905', %s)",
        (HOUSEHOLD_ID, KIRKLAND),
    )
    res = await call(
        seeded, MEMBER_ID, "GET", f"/api/v1/foods/foods/{KIRKLAND}/product-page"
    )
    assert res.status_code == 200, res.text
    page = res.json()
    assert (page["food"]["id"], page["plain"]["id"]) == (KIRKLAND, EGGS)
    assert page["barcodes"] == ["0012345678905"]
    score = page["score"]
    assert score["label"] != "not_enough_data"
    assert score["preset_label"] == "Balanced"
    assert [c["name"] for c in score["checks"]] == ["Ada", "Max", "Olive"]
    # The page's own words for a member's line; none when there is nothing to say.
    assert [(c["verdict"], c["short_reason"]) for c in score["checks"]] == [
        ("careful", "May contain peanut"),
        ("good", ""),
        ("good", ""),
    ]
    # A food with nothing to score has no section; its plain food is none.
    milk = await call(
        seeded, MEMBER_ID, "GET", f"/api/v1/foods/foods/{MILK}/product-page"
    )
    assert (milk.json()["score"], milk.json()["plain"]) == (None, None)
    for gone in (UNKNOWN, ELSEWHERE):
        res = await call(
            seeded, MEMBER_ID, "GET", f"/api/v1/foods/foods/{gone}/product-page"
        )
        assert res.status_code == 404


async def test_opening_a_barcode_makes_its_food_once(seeded: RealDb) -> None:
    first = await call(
        seeded, MEMBER_ID, "POST", "/api/v1/foods/barcode-opens", {"barcode": COLA}
    )
    assert first.status_code == 200, first.text
    assert first.json()["outcome"] == "food"
    again = await call(
        seeded, MEMBER_ID, "POST", "/api/v1/foods/barcode-opens",
        {"barcode": f" {COLA[:4]}-{COLA[4:]} "},
    )  # fmt: skip
    assert again.json()["food_id"] == first.json()["food_id"]
    assert again.json()["barcode"] == COLA
    assert seeded.rows(
        "select count(*) from public.food_barcodes where barcode = %s", (COLA,)
    ) == [(1,)]
    unknown = await call(
        seeded, MEMBER_ID, "POST", "/api/v1/foods/barcode-opens",
        {"barcode": "0000000000000"},
    )  # fmt: skip
    assert unknown.json() == {
        "outcome": "unknown",
        "barcode": "0000000000000",
        "food_id": None,
        "error": None,
    }
    bad = await call(
        seeded, MEMBER_ID, "POST", "/api/v1/foods/barcode-opens", {"barcode": "12"}
    )
    assert bad.status_code == 422
    assert bad.json()["field"] == "barcode"


async def test_a_barcode_lookup_that_fails_says_so(seeded: RealDb) -> None:
    seeded.execute("update public.off_sync_state set ready = false where id = 1")
    res = await call(
        seeded, MEMBER_ID, "POST", "/api/v1/foods/barcode-opens", {"barcode": COLA}
    )
    assert res.status_code == 200, res.text
    assert res.json()["outcome"] == "lookup_failed"
    assert res.json()["error"] == food_source.STILL_LOADING
    assert seeded.rows("select count(*) from public.food_barcodes") == [(0,)]


async def test_an_unknown_barcode_is_filed_under_the_food_named(
    seeded: RealDb,
) -> None:
    path = "/api/v1/foods/barcode-foods"
    milk = await call(
        seeded, MEMBER_ID, "POST", path, {"barcode": "00000012", "name": " milk "}
    )
    assert milk.status_code == 200, milk.text
    assert milk.json() == {"food_id": MILK, "barcode": "00000012"}
    # The barcode now names Milk, whatever name comes with it.
    named = await call(
        seeded, MEMBER_ID, "POST", path, {"barcode": "00000012", "name": "Tea"}
    )
    assert named.json()["food_id"] == MILK
    blank = await call(
        seeded, MEMBER_ID, "POST", path, {"barcode": "00000029", "name": " "}
    )
    assert (blank.status_code, blank.json()["detail"]) == (422, "Enter a food name.")
    bad = await call(seeded, MEMBER_ID, "POST", path, {"barcode": "x", "name": "Tea"})
    assert (bad.status_code, bad.json()["field"]) == (422, "barcode")
    tea = await call(
        seeded, MEMBER_ID, "POST", path, {"barcode": "00000029", "name": "Tea"}
    )
    assert tea.json()["food_id"] not in (MILK, None)
    assert seeded.rows(
        "select f.name from public.food_barcodes b join public.foods f "
        "on f.id = b.food_id where b.barcode = '00000029'"
    ) == [("Tea",)]


async def test_a_possible_duplicate_is_kept_separate_by_any_member(
    seeded: RealDb,
) -> None:
    listed = await call(seeded, MEMBER_ID, "GET", "/api/v1/foods/possible-duplicates")
    assert listed.status_code == 200, listed.text
    pairs = [
        (p["subject"]["name"], p["related"]["name"], p["rule"])
        for p in listed.json()["pairs"]
    ]
    assert pairs == [("Eggs", "Large Eggs", "contains_words")]
    pair = listed.json()["pairs"][0]
    # Only foods some row uses are counted (none here), as countFoodRefs does.
    assert listed.json()["ref_counts"] == {}
    body = {"subject_id": pair["subject"]["id"], "related_id": pair["related"]["id"]}
    path = "/api/v1/notices/possible-duplicates/keep-separate"
    kept = await call(seeded, MEMBER_ID, "POST", path, body)
    assert kept.status_code == 204, kept.text
    # A second tab's submit finds it kept already: the same answer, one row.
    assert (await call(seeded, MEMBER_ID, "POST", path, body)).status_code == 204
    assert seeded.rows(
        "select count(*) from public.notice_dismissals "
        "where code = 'food.possible_duplicate'"
    ) == [(1,)]
    after = await call(seeded, MEMBER_ID, "GET", "/api/v1/foods/possible-duplicates")
    assert after.json()["pairs"] == []
    stray = await call(
        seeded, MEMBER_ID, "POST", path, {"subject_id": MILK, "related_id": EGGS}
    )
    assert (stray.status_code, stray.json()["detail"]) == (
        422,
        "That notice is not open for this household.",
    )


async def _duplicate_pairs(seeded: RealDb) -> list[tuple[str, str, str]]:
    listed = await call(seeded, MEMBER_ID, "GET", "/api/v1/foods/possible-duplicates")
    assert listed.status_code == 200, listed.text
    return [
        (p["subject"]["name"], p["related"]["name"], p["rule"])
        for p in listed.json()["pairs"]
    ]


async def test_a_quick_logged_food_is_in_no_possible_duplicate_pair_and_back_when_its_mark_goes(
    seeded: RealDb,
) -> None:
    seeded.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, calories) values "
        "('00000000-0000-4000-8000-0000000d0001', %s, 'food', 'Oat Milk', "
        "'oat milk', 'ml', 45), "
        "('00000000-0000-4000-8000-0000000d0002', %s, 'food', 'oat-milk', "
        "'oat-milk', 'ml', 60)",
        (HOUSEHOLD_ID, HOUSEHOLD_ID),
    )
    everything = await _duplicate_pairs(seeded)
    # The words one name holds of another, and the same words, are two rules.
    assert {rule for *_, rule in everything} == {"contains_words", "same_words"}
    marked = [("Large Eggs",), ("oat-milk",)]
    for (name,) in marked:
        seeded.execute(
            "update public.foods set quick_logged = true where name = %s", (name,)
        )
    left = await _duplicate_pairs(seeded)
    assert left == [
        pair
        for pair in everything
        if not {pair[0], pair[1]} & {"Large Eggs", "oat-milk"}
    ]
    assert left, "the other foods still make their pairs"
    seeded.execute("update public.foods set quick_logged = false")
    assert await _duplicate_pairs(seeded) == everything


async def test_same_named_foods_whose_nutrition_clashes_are_listed_in_full(
    seeded: RealDb,
) -> None:
    # The duplicate job would not merge Oat Milk and oat-milk (their calories
    # differ), so the page offers them as a pair. Every food of every pair comes
    # with all its fields, grouped by name or not.
    seeded.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, calories) values "
        "('00000000-0000-4000-8000-0000000d0001', %s, 'food', 'Oat Milk', "
        "'oat milk', 'ml', 45), "
        "('00000000-0000-4000-8000-0000000d0002', %s, 'food', 'oat-milk', "
        "'oat-milk', 'ml', 60), "
        "('00000000-0000-4000-8000-0000000d0003', %s, 'food', 'Oats', "
        "'oats', 'g', 380)",
        (HOUSEHOLD_ID, HOUSEHOLD_ID, HOUSEHOLD_ID),
    )
    listed = await call(seeded, MEMBER_ID, "GET", "/api/v1/foods/possible-duplicates")
    assert listed.status_code == 200, listed.text
    pairs = [
        (p["subject"]["name"], p["subject"]["calories"], p["related"]["name"],
         p["related"]["calories"], p["rule"])
        for p in listed.json()["pairs"]
    ]  # fmt: skip
    assert pairs == [
        ("Eggs", 143, "Large Eggs", None, "contains_words"),
        ("Oat Milk", 45, "Milk", 64, "contains_words"),
        ("Oat Milk", 45, "oat-milk", 60, "same_words"),
        ("Oat Milk", 45, "Oats", 380, "contains_words"),
        ("oat-milk", 60, "Milk", 64, "contains_words"),
        ("oat-milk", 60, "Oats", 380, "contains_words"),
    ]


async def test_a_pair_merge_keeps_the_picked_values(seeded: RealDb) -> None:
    seeded.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "calories, protein_g, nutrition_source) values "
        "(%s, %s, 'food', 'Whole Milk', 'whole milk', 61, 3.2, 'manual')",
        (WHOLE_MILK, HOUSEHOLD_ID),
    )
    path = "/api/v1/foods/pair-merges"
    stray = await call(
        seeded, MEMBER_ID, "POST", path,
        {"keep_id": MILK, "drop_id": WHOLE_MILK, "picks": {"calories": EGGS}},
    )  # fmt: skip
    assert (stray.status_code, stray.json()["detail"]) == (422, "Invalid field pick.")
    res = await call(
        seeded, MEMBER_ID, "POST", path,
        {"keep_id": MILK, "drop_id": WHOLE_MILK, "picks": {"calories": WHOLE_MILK}},
    )  # fmt: skip
    assert res.status_code == 200, res.text
    assert seeded.rows(
        "select calories::float8, protein_g::float8 from public.foods where id = %s",
        (MILK,),
    ) == [(61.0, 3.4)]
    assert _food(seeded, WHOLE_MILK)[3] is True
    again = await call(
        seeded, MEMBER_ID, "POST", path, {"keep_id": MILK, "drop_id": WHOLE_MILK}
    )
    assert (again.status_code, again.json()["detail"]) == (422, "Unknown food.")


async def test_saved_foods_are_deleted_together_or_not_at_all(
    seeded: RealDb,
) -> None:
    path = "/api/v1/foods/saved-archives"
    for ids, message in (
        ([], "Select at least one item."),
        (["nope"], "That selection is not valid."),
        ([MILK, UNKNOWN], "Some of those are no longer there. Reload the page and select again."),
    ):  # fmt: skip
        res = await call(seeded, MEMBER_ID, "POST", path, {"food_ids": ids})
        assert (res.status_code, res.json()["detail"]) == (422, message)
    assert _food(seeded, MILK)[3] is False
    done = await call(
        seeded, MEMBER_ID, "POST", path, {"food_ids": [MILK, LARGE_EGGS, MILK]}
    )
    assert done.json() == {"status": "applied", "count": 2}
    assert (_food(seeded, MILK)[3], _food(seeded, LARGE_EGGS)[3]) == (True, True)
    # A double submit finds nothing left to do.
    repeat = await call(
        seeded, MEMBER_ID, "POST", path, {"food_ids": [MILK, LARGE_EGGS]}
    )
    assert repeat.json() == {"status": "already", "count": 0}


# ---- races (two writes of the same foods at once)
#
# Two writes of the same foods at once, through ``/api/v1``: a merge holds its foods
# (step 0 of the api's lock order) and a write filing a row under one of them waits
# for it, then answers as it would after the merge; two writes of one new name share
# the food or are refused in place. Never a 500, never a row on a merged-away food.
#
# Each race is pinned in one order: the first write runs in a transaction the test
# holds open, the second is sent and, once it waits on a lock (or answers), the first
# commits.

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
RICE = "00000000-0000-4000-8000-060000000011"
WHITE_RICE = "00000000-0000-4000-8000-060000000012"
OATS = "00000000-0000-4000-8000-060000000013"
NAMES = {RICE: "Rice", WHITE_RICE: "White Rice", OATS: "Oats", K_EGGS: "Eggs"}

type Hold = Callable[[FoodsStore], Awaitable[Any]]


@pytest.fixture
async def stocked(kitchen: RealDb) -> RealDb:
    """Rice, White Rice and Oats, each with 100 g in the fridge and a line."""
    kitchen.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit) values (%s, %s, 'food', 'Rice', 'rice', 'g'), "
        "(%s, %s, 'food', 'White Rice', 'white rice', 'g'), "
        "(%s, %s, 'food', 'Oats', 'oats', 'g')",
        (RICE, HOUSEHOLD_ID, WHITE_RICE, HOUSEHOLD_ID, OATS, HOUSEHOLD_ID),
    )
    for food in (RICE, WHITE_RICE, OATS):
        await kitchen_service.apply_movement(
            OWNER,
            kitchen_service.MovementInput(
                household_id=HOUSEHOLD_ID,
                food_id=food,
                delta=100,
                unit="g",
                reason="adjust",
                location_id=FRIDGE,
            ),
        )
        await kitchen_service.add_line(
            OWNER,
            HOUSEHOLD_ID,
            kind="food",
            food_id=food,
            store_id=STORE,
            amount=1,
            unit="each",
        )
    return kitchen


async def _waiting_or_done(real: RealDb, racing: asyncio.Task[Any]) -> None:
    """Returns once another session waits for a lock, or the racing call answered
    without waiting (the bug these tests pin)."""
    for _ in range(600):
        if racing.done():
            return
        waiting = real.scalar(
            "select count(*) from pg_stat_activity where datname = current_database() "
            "and wait_event_type = 'Lock'"
        )
        if waiting >= 1:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the second write neither waited nor answered")


async def _while_held(
    real: RealDb, hold: Hold, method: str, path: str, body: Any
) -> httpx.Response:
    """The owner's ``method path`` sent while ``hold`` has run in an open transaction,
    which commits once the request waits on it."""
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        outside = contextvars.copy_context()  # the request runs its own transaction
        async with run(OWNER) as tx:
            await hold(FoodsStore(tx))
            racing = asyncio.create_task(
                client.request(method, path, json=body), context=outside
            )
            await _waiting_or_done(real, racing)
        return await asyncio.wait_for(racing, 30)


async def _while_blocked(
    real: RealDb, statement: str, params: tuple[Any, ...], method: str, path: str,
    body: Any,
) -> httpx.Response:  # fmt: skip
    """The owner's ``method path`` sent while another session's uncommitted
    ``statement`` holds a name; it commits once the request waits on it."""
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        with psycopg.connect(real.owner_url) as blocker:
            blocker.execute(statement, params)  # pyright: ignore[reportArgumentType]
            racing = asyncio.create_task(client.request(method, path, json=body))
            await _waiting_or_done(real, racing)
            blocker.commit()
        return await asyncio.wait_for(racing, 30)


def _on_archived_foods(real: RealDb) -> list[str]:
    """Every fridge item, movement, line and filed product that names an archived
    food: none, after any merge."""
    found = real.rows(
        "select 'item' as kind, f.name from public.fridge_items x "
        "join public.foods f on f.id = x.food_id where f.archived_at is not null "
        "union all select 'movement', f.name from public.stock_movements x "
        "join public.foods f on f.id = x.food_id where f.archived_at is not null "
        "union all select 'line', f.name from public.grocery_lines x "
        "join public.foods f on f.id = x.food_id where f.archived_at is not null "
        "union all select 'product', f.name from public.foods x "
        "join public.foods f on f.id = x.generic_food_id where f.archived_at is not null"
    )
    return sorted(f"{kind}:{name}" for kind, name in found)


def _stock_by_food(real: RealDb) -> dict[str, tuple[float, float]]:
    """Each food's grams in the fridge and in its movements (they must agree)."""
    rows = real.rows(
        "select f.name, "
        "(select coalesce(sum(amount), 0)::float8 from public.fridge_items "
        " where food_id = f.id) as stock, "
        "(select coalesce(sum(delta), 0)::float8 from public.stock_movements "
        " where food_id = f.id) as ledger "
        "from public.foods f where f.household_id = %s and f.kind = 'food' "
        "and f.id = any(%s::uuid[])",
        (HOUSEHOLD_ID, [RICE, WHITE_RICE, OATS]),
    )
    return {str(name): (stock, ledger) for name, stock, ledger in rows}


def _archived(real: RealDb) -> list[str]:
    return sorted(
        str(name)
        for (name,) in real.rows(
            "select name from public.foods where archived_at is not null "
            "and household_id = %s",
            (HOUSEHOLD_ID,),
        )
    )


def _pair_merge(keep: str, drop: str) -> Hold:
    return lambda store: service.merge_food_pair(store, HOUSEHOLD_ID, keep, drop, {})


def _merge(keep: str, drop: str) -> Hold:
    return lambda store: service.merge_foods(store, HOUSEHOLD_ID, keep, drop)


# ---- a merge and a write that files a row under one of its foods


async def test_a_saved_merge_of_a_pair_merge_s_kept_food_waits_and_moves_it_all(
    stocked: RealDb,
) -> None:
    """Merging White Rice into Rice, while Rice is merged into Oats: the second
    merge waits for the first, so it moves what the first moved onto Rice too."""
    res = await _while_held(
        stocked,
        _pair_merge(RICE, WHITE_RICE),
        "POST",
        "/api/v1/foods/merges",
        {"keep_id": OATS, "drop_id": RICE},
    )
    assert res.status_code == 200, res.text
    assert _archived(stocked) == ["Rice", "White Rice"]
    assert _on_archived_foods(stocked) == []
    assert _stock_by_food(stocked)["Oats"] == (300, 300)
    lines = stocked.scalar(
        "select count(*) from public.grocery_lines where food_id = %s", (OATS,)
    )
    assert lines == 3


async def test_a_grocery_add_of_a_food_merged_meanwhile_is_unknown_food(
    stocked: RealDb,
) -> None:
    res = await _while_held(
        stocked,
        _merge(OATS, RICE),
        "POST",
        "/api/v1/kitchen/grocery-lines",
        {"kind": "food", "food_id": RICE, "store_id": STORE, "amount": 2,
         "unit": "each"},
    )  # fmt: skip
    assert res.status_code == 422, res.text
    assert res.json()["detail"] == "Unknown food."
    assert _on_archived_foods(stocked) == []
    assert stocked.scalar("select count(*) from public.grocery_lines") == 3


async def test_a_saved_edit_filing_under_a_food_merged_meanwhile_is_unknown_food(
    stocked: RealDb,
) -> None:
    res = await _while_held(
        stocked,
        _merge(OATS, RICE),
        "PATCH",
        f"/api/v1/foods/foods/{K_EGGS}",
        {"name": "Eggs", "generic_food_id": RICE},
    )
    assert res.status_code == 422, res.text
    assert res.json()["detail"] == "Unknown food."
    assert _on_archived_foods(stocked) == []
    generic = stocked.scalar(
        "select generic_food_id from public.foods where id = %s", (K_EGGS,)
    )
    assert generic is None


# ---- merges that deadlocked: the second is refused in place


async def test_crossed_saved_merges_refuse_the_second_as_unknown_food(
    stocked: RealDb,
) -> None:
    res = await _while_held(
        stocked,
        _merge(RICE, WHITE_RICE),
        "POST",
        "/api/v1/foods/merges",
        {"keep_id": WHITE_RICE, "drop_id": RICE},
    )
    assert res.status_code == 422, res.text
    assert res.json()["detail"] == "Unknown food."
    assert _archived(stocked) == ["White Rice"]
    assert _on_archived_foods(stocked) == []
    assert _stock_by_food(stocked)["Rice"] == (200, 200)


async def test_a_fridge_add_of_a_pair_merge_s_dropped_food_is_unknown_food(
    stocked: RealDb,
) -> None:
    res = await _while_held(
        stocked,
        _pair_merge(RICE, WHITE_RICE),
        "POST",
        "/api/v1/kitchen/fridge-items",
        {"location_id": FRIDGE, "kind": "food", "food_id": WHITE_RICE,
         "amount": 50, "unit": "g"},
    )  # fmt: skip
    assert res.status_code == 422, res.text
    assert res.json()["detail"] == "Unknown food."
    assert _on_archived_foods(stocked) == []
    stock = _stock_by_food(stocked)
    assert stock["Rice"] == (200, 200)
    assert all(on_hand == ledger for on_hand, ledger in stock.values())


# ---- archiving a food rewrites only the links of the foods it names
#
# Eggs (the kitchen's) has a product, Kirkland Eggs, which is its usual. Archiving
# one of them unlinks the other; another write of that other food made at once is
# kept, and a food merged away meanwhile stays archived.

KIRK = "00000000-0000-4000-8000-060000000031"


@pytest.fixture
def family(stocked: RealDb) -> RealDb:
    stocked.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, generic_food_id) values "
        "(%s, %s, 'food', 'Kirkland Eggs', 'kirkland eggs', 'each', %s)",
        (KIRK, HOUSEHOLD_ID, K_EGGS),
    )
    stocked.execute(
        "update public.foods set usual_product_id = %s where id = %s", (KIRK, K_EGGS)
    )
    return stocked


def _edit(food_id: str, **fields: Any) -> Hold:
    return lambda store: service.update_food(
        store, HOUSEHOLD_ID, food_id, service.FoodPatch(**fields)
    )


def _links(real: RealDb, food_id: str) -> tuple[Any, ...]:
    """A food's calories, plain food, usual product and whether it is archived."""
    return real.rows(
        "select calories::float8, generic_food_id::text, usual_product_id::text, "
        "archived_at is not null from public.foods where id = %s",
        (food_id,),
    )[0]


async def test_a_bulk_delete_keeps_an_edit_of_its_product_made_meanwhile(
    family: RealDb,
) -> None:
    res = await _while_held(
        family,
        _edit(KIRK, calories=999),
        "POST",
        "/api/v1/foods/saved-archives",
        {"food_ids": [K_EGGS]},
    )
    assert res.status_code == 200, res.text
    assert _links(family, KIRK) == (999, None, None, False)
    assert _archived(family) == ["Eggs"]


async def test_archiving_a_product_keeps_an_edit_of_its_plain_food_made_meanwhile(
    family: RealDb,
) -> None:
    res = await _while_held(
        family,
        _edit(K_EGGS, calories=155),
        "PATCH",
        f"/api/v1/foods/foods/{KIRK}",
        {"archived": True},
    )
    assert res.status_code == 200, res.text
    assert _links(family, K_EGGS) == (155, None, None, False)
    assert _archived(family) == ["Kirkland Eggs"]


async def test_a_bulk_delete_keeps_a_re_filing_of_its_product_made_meanwhile(
    family: RealDb,
) -> None:
    res = await _while_held(
        family,
        lambda store: service.link_product(store, HOUSEHOLD_ID, KIRK, OATS),
        "POST",
        "/api/v1/foods/saved-archives",
        {"food_ids": [K_EGGS]},
    )
    assert res.status_code == 200, res.text
    assert _links(family, KIRK) == (None, OATS, None, False)


async def test_a_bulk_delete_leaves_a_product_merged_away_meanwhile_archived(
    family: RealDb,
) -> None:
    """Kirkland Eggs merged into Milk files Milk under Eggs; deleting Eggs then
    unfiles Milk, and Kirkland Eggs stays merged away."""
    res = await _while_held(
        family,
        _merge(K_MILK, KIRK),
        "POST",
        "/api/v1/foods/saved-archives",
        {"food_ids": [K_EGGS]},
    )
    assert res.status_code == 200, res.text
    assert _archived(family) == ["Eggs", "Kirkland Eggs"]
    assert _links(family, K_MILK)[1:] == (None, None, False)
    assert _on_archived_foods(family) == []


async def test_re_filing_a_product_keeps_an_edit_of_its_old_plain_food(
    family: RealDb,
) -> None:
    res = await _while_held(
        family,
        _edit(K_EGGS, calories=155),
        "PATCH",
        f"/api/v1/foods/foods/{KIRK}",
        {"name": "Kirkland Eggs", "generic_food_id": OATS},
    )
    assert res.status_code == 200, res.text
    assert _links(family, K_EGGS) == (155, None, None, False)
    assert _links(family, KIRK) == (None, OATS, None, False)


async def test_a_bulk_delete_counts_a_food_merged_away_meanwhile_as_done(
    stocked: RealDb,
) -> None:
    """As the serial order answers: the merge first, then the delete archives Oats
    and finds Rice already gone."""
    res = await _while_held(
        stocked,
        _merge(OATS, RICE),
        "POST",
        "/api/v1/foods/saved-archives",
        {"food_ids": [OATS, RICE]},
    )
    assert res.status_code == 200, res.text
    assert res.json() == {"status": "applied", "count": 1}
    assert _archived(stocked) == ["Oats", "Rice"]


# ---- a store, place or item write racing a merge: both go through
#
# The merge takes its foods first; the other write takes the foods it touches before
# any store, item or line, so it waits for the merge and never holds a row the merge
# then needs. Each race here holds the merge's food locks, sends the other write,
# and finishes the merge once that write waits.


async def _while_held_then(
    real: RealDb, first: Hold, then: Hold, method: str, path: str, body: Any
) -> httpx.Response:
    """``first`` runs in an open transaction, the owner's request is sent, and once
    it waits on a lock ``then`` runs in the same transaction, which commits. A
    request that took a row ``then`` needs before it waited deadlocks with it."""
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        outside = contextvars.copy_context()
        async with run(OWNER) as tx:
            await first(FoodsStore(tx))
            racing = asyncio.create_task(
                client.request(method, path, json=body), context=outside
            )
            await _waiting_or_done(real, racing)
            await then(FoodsStore(tx))
        return await asyncio.wait_for(racing, 30)


def _merge_locks(keep: str, drop: str) -> Hold:
    return lambda store: service.lock_merge(store, HOUSEHOLD_ID, keep, drop)


async def test_a_store_delete_racing_a_merge_of_a_food_it_is_the_usual_store_of(
    stocked: RealDb,
) -> None:
    stocked.execute(
        "update public.foods set usual_store_id = %s where id = %s", (STORE, RICE)
    )
    res = await _while_held_then(
        stocked,
        _merge_locks(OATS, RICE),
        _merge(OATS, RICE),
        "DELETE",
        f"/api/v1/kitchen/stores/{STORE}?mode=move&move_to={SECOND_STORE}",
        None,
    )
    assert res.status_code == 204, res.text
    assert _archived(stocked) == ["Rice"]
    assert _on_archived_foods(stocked) == []
    assert stocked.rows(
        "select store_id::text, count(*) from public.grocery_lines group by 1"
    ) == [(SECOND_STORE, 3)]
    assert stocked.scalar(
        "select count(*) from public.foods where usual_store_id is not null"
    ) == 0  # fmt: skip


async def test_an_item_delete_racing_a_merge_of_its_food_goes_through(
    stocked: RealDb,
) -> None:
    item = stocked.scalar(
        "select id::text from public.fridge_items where food_id = %s", (RICE,)
    )
    res = await _while_held_then(
        stocked,
        _merge_locks(OATS, RICE),
        _merge(OATS, RICE),
        "DELETE",
        f"/api/v1/kitchen/fridge-items/{item}",
        None,
    )
    assert res.status_code == 204, res.text
    assert _on_archived_foods(stocked) == []
    assert _stock_by_food(stocked)["Oats"] == (100, 100)


async def test_a_place_delete_racing_a_merge_of_a_food_filed_there_goes_through(
    stocked: RealDb,
) -> None:
    res = await _while_held_then(
        stocked,
        _merge_locks(OATS, RICE),
        _merge(OATS, RICE),
        "DELETE",
        f"/api/v1/kitchen/fridge-locations/{FRIDGE}",
        None,
    )
    assert res.status_code == 204, res.text
    assert _on_archived_foods(stocked) == []
    assert stocked.scalar("select count(*) from public.fridge_items") == 0
    stock = _stock_by_food(stocked)
    assert all(on_hand == ledger == 0 for on_hand, ledger in stock.values())


# ---- a row that comes to name a merged food while the merge waits
#
# The merge reads which foods it rewrites before it locks them. One filed under the
# dropped food (or named by the kept one) after that read is locked with the rest,
# in id order, and only its link is written: an edit of it is kept, and a second
# merge waiting on it answers as it would after the first.

ROLLED_OATS = "00000000-0000-4000-8000-060000000010"  # sorts before Rice


async def _blocked_by(real: RealDb, racing: asyncio.Task[Any], pid: int) -> None:
    """Returns once a session waits on a lock ``pid`` holds, or ``racing`` answered."""
    for _ in range(600):
        if racing.done():
            return
        if real.scalar(
            "select count(*) from pg_stat_activity "
            "where %s = any(pg_blocking_pids(pid))",
            (pid,),
        ):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the request never waited on that session")


async def _waiting(real: RealDb, count: int) -> None:
    for _ in range(600):
        if (
            real.scalar(
                "select count(*) from pg_stat_activity where "
                "datname = current_database() and wait_event_type = 'Lock'"
            )
            >= count
        ):
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{count} sessions never waited")


async def test_a_merge_keeps_an_edit_of_a_product_filed_under_the_dropped_food_meanwhile(
    stocked: RealDb,
) -> None:
    """Oats is filed under Rice after the merge of Rice into
    White Rice read what to lock, and Oats' calories are edited while the merge
    runs. Serially the edit is kept and Oats ends under White Rice."""
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(stocked), stocked) as client:
        client.cookies.set("nm_session", token)
        with (
            psycopg.connect(stocked.owner_url) as holder,
            psycopg.connect(stocked.owner_url, autocommit=True) as filer,
            psycopg.connect(stocked.owner_url) as editor,
        ):
            holder.execute(
                "select 1 from public.foods where id = %s for key share", (RICE,)
            )
            racing = asyncio.create_task(
                client.post(
                    "/api/v1/foods/merges",
                    json={"keep_id": WHITE_RICE, "drop_id": RICE},
                )
            )
            await _waiting_or_done(stocked, racing)  # it read, and waits for Rice
            filer.execute(
                "update public.foods set generic_food_id = %s where id = %s",
                (RICE, OATS),
            )
            editor.execute(
                "update public.foods set calories = 999 where id = %s", (OATS,)
            )
            row = editor.execute("select pg_backend_pid()").fetchone()
            assert row is not None
            holder.commit()
            await _blocked_by(stocked, racing, row[0])
            editor.commit()
        res = await asyncio.wait_for(racing, 30)
    assert res.status_code == 200, res.text
    assert _links(stocked, OATS) == (999, WHITE_RICE, None, False)
    assert _archived(stocked) == ["Rice"]
    assert _on_archived_foods(stocked) == []


async def test_a_merge_into_a_new_usual_product_racing_a_pair_merge_answers_in_turn(
    stocked: RealDb,
) -> None:
    """Rolled Oats becomes Rice's usual product while a pair
    merge keeping Rice and a merge of Rice into Rolled Oats wait for it. The pair
    merge goes through and the other is refused as the serial order refuses it,
    never "Try again"."""
    stocked.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit) values (%s, %s, 'food', 'Rolled Oats', 'rolled oats', 'g')",
        (ROLLED_OATS, HOUSEHOLD_ID),
    )
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(stocked), stocked) as client:
        client.cookies.set("nm_session", token)
        # Each request runs its own transaction, outside the held one.
        outside = [contextvars.copy_context() for _ in range(2)]
        async with run(OWNER) as tx:
            await service.set_usual_product(
                FoodsStore(tx), HOUSEHOLD_ID, RICE, ROLLED_OATS
            )
            pair = asyncio.create_task(
                client.post(
                    "/api/v1/foods/pair-merges",
                    json={"keep_id": RICE, "drop_id": WHITE_RICE},
                ),
                context=outside[0],
            )
            await _waiting(stocked, 1)
            merge = asyncio.create_task(
                client.post(
                    "/api/v1/foods/merges",
                    json={"keep_id": ROLLED_OATS, "drop_id": RICE},
                ),
                context=outside[1],
            )
            await _waiting(stocked, 2)
        paired, merged = await asyncio.wait_for(asyncio.gather(pair, merge), 30)
    assert paired.status_code == 200, paired.text
    assert merged.status_code == 422, merged.text
    assert merged.json()["detail"] == (
        "Those are already the same food. Use Set usual instead."
    )
    assert _archived(stocked) == ["White Rice"]
    assert _links(stocked, ROLLED_OATS)[1:] == (RICE, None, False)
    assert _on_archived_foods(stocked) == []


# ---- a food that comes to name a store while its delete waits
#
# The delete reads which foods name the store before it locks them and the store.
# One that names it by the time the store is held is taken with the rest again, in
# order, never late: the write holding it and waiting for the store goes first.


async def _requests_while_held(
    real: RealDb, hold: Hold, *requests: tuple[str, str, Any]
) -> list[httpx.Response]:
    """``hold`` runs in an open transaction; each request is sent once the ones
    before it wait on a lock, and the transaction commits once all of them wait."""
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        # Each request runs its own transaction, outside the held one.
        outside = [contextvars.copy_context() for _ in requests]
        async with run(OWNER) as tx:
            await hold(FoodsStore(tx))
            sent: list[asyncio.Task[httpx.Response]] = []
            for (method, path, body), context in zip(requests, outside, strict=True):
                sent.append(
                    asyncio.create_task(
                        client.request(method, path, json=body), context=context
                    )
                )
                await _waiting(real, len(sent))
        return list(await asyncio.wait_for(asyncio.gather(*sent), 30))


async def test_a_store_delete_racing_a_merge_that_names_the_store_and_an_edit_of_it(
    stocked: RealDb,
) -> None:
    """Rice (usual store Main) is merged into Oats, which takes
    Main, while Main is deleted and a Saved edit gives Oats Main as its usual store.
    Serially the edit goes through and the delete then clears Oats' store."""
    stocked.execute(
        "update public.foods set usual_store_id = %s where id = %s", (STORE, RICE)
    )
    deleted, edited = await _requests_while_held(
        stocked,
        _merge(OATS, RICE),
        ("DELETE", f"/api/v1/kitchen/stores/{STORE}?mode=move&move_to={SECOND_STORE}",
         None),
        ("PATCH", f"/api/v1/foods/foods/{OATS}", {"usual_store_id": STORE}),
    )  # fmt: skip
    assert deleted.status_code == 204, deleted.text
    assert edited.status_code == 200, edited.text
    assert stocked.scalar(
        "select count(*) from public.foods where usual_store_id is not null"
    ) == 0  # fmt: skip
    assert _archived(stocked) == ["Rice"]


async def test_crossed_store_deletes_racing_a_usual_store_change_answer_in_turn(
    stocked: RealDb,
) -> None:
    """Rice's usual store moves from Main to Second while
    Main is deleted (lines to Second) and Second is deleted (lines to Main). Main's
    delete goes through; Second's then finds the store its lines would move to
    gone: "Unknown store.", as c3cb1483 answered."""
    stocked.execute(
        "update public.foods set usual_store_id = %s where id = %s", (STORE, RICE)
    )

    async def usual_store_second(store: FoodsStore) -> None:
        await store.lock_foods(HOUSEHOLD_ID, {RICE: "no key update"})
        assert await kitchen_service.hold_store(store.tx, HOUSEHOLD_ID, SECOND_STORE)
        await store.tx.execute(
            "update public.foods set usual_store_id = %s where id = %s",
            (SECOND_STORE, RICE),
        )

    main, second = await _requests_while_held(
        stocked,
        usual_store_second,
        ("DELETE", f"/api/v1/kitchen/stores/{STORE}?mode=move&move_to={SECOND_STORE}",
         None),
        ("DELETE", f"/api/v1/kitchen/stores/{SECOND_STORE}?mode=move&move_to={STORE}",
         None),
    )  # fmt: skip
    assert main.status_code == 204, main.text
    assert second.status_code == 422, second.text
    assert second.json()["detail"] == "Unknown store."
    assert stocked.rows(
        "select store_id::text, count(*) from public.grocery_lines group by 1"
    ) == [(SECOND_STORE, 3)]
    assert stocked.rows(
        "select usual_store_id::text from public.foods where id = %s", (RICE,)
    ) == [(SECOND_STORE,)]


# ---- a write filing a row into a place or store deleted meanwhile
#
# The write key-share locks the place or store before it writes, so it waits for
# the delete and then refuses the place or store as gone, never a server fault.


async def test_an_item_moved_into_a_place_deleted_meanwhile_is_unknown_location(
    stocked: RealDb,
) -> None:
    item = stocked.scalar(
        "select id::text from public.fridge_items where food_id = %s", (RICE,)
    )
    res = await _while_blocked(
        stocked,
        "delete from public.fridge_locations where id = %s",
        (PANTRY,),
        "PATCH",
        f"/api/v1/kitchen/fridge-items/{item}",
        {"location_id": PANTRY},
    )
    assert res.status_code == 422, res.text
    assert res.json()["detail"] == "Unknown location."
    assert stocked.scalar(
        "select location_id::text from public.fridge_items where id = %s", (item,)
    ) == FRIDGE  # fmt: skip


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("PATCH", f"/api/v1/foods/foods/{K_MILK}",
         {"name": "Milk", "usual_store_id": SECOND_STORE}),
        ("PUT", f"/api/v1/foods/foods/{K_MILK}/usual-product",
         {"product_id": None, "usual_store_id": SECOND_STORE}),
    ],
    ids=["saved edit", "usual sheet"],
)  # fmt: skip
async def test_a_usual_store_deleted_meanwhile_is_unknown_store(
    stocked: RealDb, method: str, path: str, body: Any
) -> None:
    res = await _while_blocked(
        stocked,
        "delete from public.grocery_stores where id = %s",
        (SECOND_STORE,),
        method,
        path,
        body,
    )
    assert res.status_code == 422, res.text
    assert res.json()["detail"] == "Unknown store."
    assert stocked.scalar(
        "select usual_store_id from public.foods where id = %s", (K_MILK,)
    ) is None  # fmt: skip


async def test_a_section_added_to_a_store_deleted_meanwhile_is_unknown_store(
    stocked: RealDb,
) -> None:
    res = await _while_blocked(
        stocked,
        "delete from public.grocery_stores where id = %s",
        (SECOND_STORE,),
        "POST",
        f"/api/v1/kitchen/stores/{SECOND_STORE}/sections",
        {"name": "Bakery"},
    )
    assert res.status_code == 422, res.text
    assert res.json()["detail"] == "Unknown store."


# ---- two writes of one new name


_NEW_FOOD = (
    "insert into public.foods (id, household_id, kind, name, normalized_name, "
    "default_unit) values ('00000000-0000-4000-8000-060000000021', %s, 'food', "
    "%s, %s, 'g')"
)


async def test_a_grocery_add_of_a_name_made_meanwhile_uses_that_food(
    stocked: RealDb,
) -> None:
    res = await _while_blocked(
        stocked,
        _NEW_FOOD,
        (HOUSEHOLD_ID, "Quinoa", "quinoa"),
        "POST",
        "/api/v1/kitchen/grocery-lines",
        {"kind": "food", "name": "Quinoa", "store_id": STORE, "amount": 1,
         "unit": "each", "new_food": True},
    )  # fmt: skip
    assert res.status_code == 201, res.text
    assert res.json()["food_id"] == "00000000-0000-4000-8000-060000000021"
    assert stocked.scalar(
        "select count(*) from public.foods where normalized_name = 'quinoa'"
    ) == 1  # fmt: skip


async def test_a_saved_rename_to_a_name_taken_meanwhile_is_refused_in_place(
    stocked: RealDb,
) -> None:
    res = await _while_blocked(
        stocked,
        "update public.foods set name = 'Oat milk', normalized_name = 'oat milk' "
        "where id = %s",
        (FLOUR,),
        "PATCH",
        f"/api/v1/foods/foods/{K_MILK}",
        {"name": "Oat milk"},
    )
    assert res.status_code == 422, res.text
    assert res.json()["detail"] == "That food already exists."
    assert stocked.scalar("select name from public.foods where id = %s", (K_MILK,)) == (
        "Milk"
    )


async def test_a_product_typed_under_a_usual_meanwhile_is_refused_in_place(
    stocked: RealDb,
) -> None:
    res = await _while_blocked(
        stocked,
        _NEW_FOOD,
        (HOUSEHOLD_ID, "Farm eggs", "farm eggs"),
        "POST",
        f"/api/v1/foods/foods/{K_EGGS}/products",
        {"new_product": {"name": "Farm eggs"}},
    )
    assert res.status_code == 422, res.text
    assert res.json()["detail"] == (
        "Failed to add food: duplicate key value violates unique constraint "
        '"foods_household_name_uniq"'
    )


# ---- an id in a body that is not a uuid


async def _send(real: RealDb, method: str, path: str, body: Any) -> httpx.Response:
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, path, json=body)


@pytest.mark.parametrize(
    ("field", "value"),
    [("generic_food_id", "abc"), ("usual_product_id", "abc")],
)
async def test_a_saved_edit_linking_a_food_that_is_not_a_uuid_is_unknown_food(
    stocked: RealDb, field: str, value: str
) -> None:
    res = await _send(
        stocked,
        "PATCH",
        f"/api/v1/foods/foods/{K_EGGS}",
        {"name": "Eggs", field: value},
    )
    assert res.status_code == 422, res.text
    assert res.json()["detail"] == "Unknown food."


_JUNK = "zzz"
_BODY_IDS: list[tuple[str, str, Any]] = [
    ("PATCH", f"/api/v1/foods/foods/{K_EGGS}", {"usual_store_id": _JUNK}),
    ("PATCH", f"/api/v1/foods/foods/{K_EGGS}", {"generic_food_id": _JUNK}),
    ("PATCH", f"/api/v1/foods/foods/{K_EGGS}", {"usual_product_id": _JUNK}),
    ("POST", "/api/v1/foods/merges", {"keep_id": _JUNK, "drop_id": "yyy"}),
    ("POST", "/api/v1/foods/merges", {"keep_id": K_EGGS, "drop_id": _JUNK}),
    ("POST", "/api/v1/foods/pair-merges",
     {"keep_id": RICE, "drop_id": WHITE_RICE, "picks": {"calories": _JUNK}}),
    ("POST", f"/api/v1/foods/foods/{K_EGGS}/products", {"product_id": _JUNK}),
    ("PUT", f"/api/v1/foods/foods/{K_EGGS}/usual-product",
     {"product_id": None, "usual_store_id": _JUNK}),
    ("POST", "/api/v1/foods/usuals",
     {"from_product": {"product_id": RICE, "food_id": _JUNK}}),
    ("POST", "/api/v1/foods/usuals",
     {"from_product": {"product_id": RICE, "new_food_name": "Grain",
                       "usual_store_id": _JUNK}}),
    ("POST", "/api/v1/foods/usuals",
     {"by_hand": {"name": "Spelt", "basis": "100g", "usual_store_id": _JUNK}}),
    ("POST", "/api/v1/foods/saved-archives", {"food_ids": [_JUNK]}),
    ("PATCH", "/api/v1/kitchen/store-preferences", {"default_store_id": _JUNK}),
    ("POST", "/api/v1/kitchen/stores/reorder", {"order": [_JUNK]}),
    ("POST", "/api/v1/kitchen/stores/reorder", {"move": f"{_JUNK}:up"}),
    ("POST", f"/api/v1/kitchen/stores/{STORE}/sections/reorder", {"order": [_JUNK]}),
    ("POST", f"/api/v1/kitchen/stores/{STORE}/sections/reorder",
     {"move": f"{_JUNK}:down"}),
    ("DELETE", f"/api/v1/kitchen/stores/{STORE}?move_to={_JUNK}", None),
    ("POST", "/api/v1/notices/possible-duplicates/keep-separate",
     {"subject_id": _JUNK, "related_id": RICE}),
    ("POST", "/api/v1/kitchen/grocery-lines/put-away",
     {"line_ids": [], "lines": [{"line_id": _JUNK}]}),
]  # fmt: skip


@pytest.mark.parametrize(("method", "path", "body"), _BODY_IDS)
async def test_an_id_in_a_body_that_is_not_a_uuid_is_never_a_server_fault(
    stocked: RealDb, method: str, path: str, body: Any
) -> None:
    res = await _send(stocked, method, path, body)
    assert res.status_code < 500, res.text


# ---- the typeahead reads its barcodes once


class _OneBarcodeRead(FoodsStore):
    """A store that refuses the one-food barcode read the search must not loop on."""

    async def list_barcodes(self, household_id: str, food_id: str) -> list[str]:
        raise AssertionError("the search read one food's barcodes at a time")


async def test_the_search_reads_every_matched_food_s_barcodes_in_one_read(
    stocked: RealDb,
) -> None:
    stocked.execute(
        "insert into public.food_barcodes (household_id, barcode, food_id) values "
        "(%s, '5000000000017', %s), (%s, '5000000000024', %s)",
        (HOUSEHOLD_ID, WHITE_RICE, HOUSEHOLD_ID, RICE),
    )
    async with run(OWNER) as tx:
        hits = await service.search_food_catalog(
            _OneBarcodeRead(tx), HOUSEHOLD_ID, "rice", []
        )
    assert {h["name"]: h["barcode"] for h in hits} == {
        "Rice": "5000000000024",
        "White Rice": "5000000000017",
    }


# ---- a refused usual store or amount names why and writes nothing, the store
#      first (d3bb0311 foods-usual-purchase.test.ts: "usual purchase rejections:
#      exact message and nothing written", "parseUsualPurchase invalid unit before
#      bad amount", "rejected usual purchase leaves rows unchanged")

_FOREIGN_STORE = "00000000-0000-4000-8000-070000000099"
_PURCHASE_REFUSALS: list[tuple[str, dict[str, Any], str]] = [
    ("bad unit", {"usual_amount": {"amount": 1, "unit": "nope"}},
     "Pick a known unit for the usual amount."),
    ("amount 0", {"usual_amount": {"amount": 0, "unit": "g"}},
     "The usual amount must be greater than zero."),
    ("negative amount", {"usual_amount": {"amount": -2, "unit": "g"}},
     "The usual amount must be greater than zero."),
    ("amount without unit", {"usual_amount": {"amount": 2, "unit": ""}},
     "Enter a usual amount with its unit."),
    ("unit without amount", {"usual_amount": {"amount": None, "unit": "g"}},
     "Enter a usual amount with its unit."),
    ("unknown unit before a non-positive amount",
     {"usual_amount": {"amount": -1, "unit": "badu"}},
     "Pick a known unit for the usual amount."),
    ("another household's store", {"usual_store_id": _FOREIGN_STORE},
     "Unknown store."),
    ("the store before the amount",
     {"usual_store_id": _FOREIGN_STORE, "usual_amount": {"amount": 1, "unit": "nope"}},
     "Unknown store."),
]  # fmt: skip


def _foods_rows(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select id::text, generic_food_id::text, usual_product_id::text, "
        "usual_store_id::text, usual_amount::text, usual_unit, updated_at::text "
        "from public.foods order by id"
    )


# Both writers read the purchase through one parser (``parse_usual_purchase``): the
# saved edit is held to every refusal and its order, the usual sheet to one amount
# and one store refusal, which show it parses before it writes.
_SHEET_REFUSALS = {"bad unit", "another household's store"}


@pytest.mark.parametrize(
    ("writer", "purchase", "message"),
    [
        pytest.param(writer, p, m, id=f"{name}-{writer}")
        for writer in ("saved edit", "usual sheet")
        for name, p, m in _PURCHASE_REFUSALS
        if writer == "saved edit" or name in _SHEET_REFUSALS
    ],
)
async def test_a_refused_usual_purchase_says_why_and_writes_nothing(
    seeded: RealDb, writer: str, purchase: dict[str, Any], message: str
) -> None:
    """The product is filed under Eggs but not yet its usual, so the usual sheet
    would change Eggs if it wrote anything before checking."""
    seeded.execute(
        "update public.foods set usual_product_id = null where id = %s", (EGGS,)
    )
    seeded.execute(
        "insert into public.grocery_stores (id, household_id, name, sort_order) "
        "values (%s, %s, 'Far', 0)",
        (_FOREIGN_STORE, OTHER_HOUSEHOLD_ID),
    )
    before = _foods_rows(seeded)
    if writer == "saved edit":
        res = await call(
            seeded, OWNER_ID, "PATCH", f"/api/v1/foods/foods/{EGGS}", purchase
        )
    else:
        res = await call(
            seeded,
            OWNER_ID,
            "PUT",
            f"/api/v1/foods/foods/{EGGS}/usual-product",
            {"product_id": KIRKLAND, **purchase},
        )
    assert (res.status_code, res.json()["detail"]) == (422, message)
    assert _foods_rows(seeded) == before


async def test_a_written_spelling_of_a_unit_is_saved_as_the_standard_unit(
    seeded: RealDb,
) -> None:
    res = await call(
        seeded,
        OWNER_ID,
        "PUT",
        f"/api/v1/foods/foods/{EGGS}/usual-product",
        {"product_id": KIRKLAND, "usual_amount": {"amount": 2, "unit": " Pints "}},
    )
    assert res.status_code == 200, res.text
    assert seeded.rows(
        "select usual_amount::float, usual_unit from public.foods where id = %s",
        (KIRKLAND,),
    ) == [(2.0, "pint")]


# ---- d3bb0311's ``domain/score-settings.test.ts``: the viewer's own choice, else the
# household's, else Balanced; a switch keeps the rest of the record

_MINE = "/api/v1/foods/score-settings/me"
_HOUSE = "/api/v1/foods/score-settings/household"


def _preset_weights(name: str) -> dict[str, int]:
    from foodable_api.core import product_score as ps

    return dict(ps.SCORE_PRESETS[name])


async def _mine(real: RealDb, user: str = MEMBER_ID) -> dict[str, Any]:
    return (await call(real, user, "GET", _MINE)).json()


async def _house_default(real: RealDb, choice: Any) -> None:
    done = await call(real, OWNER_ID, "PUT", _HOUSE, {"choice": choice})
    assert done.status_code == 200, done.text


def _stored(real: RealDb) -> tuple[Any, ...] | None:
    rows = real.rows(
        "select preset, weights, warn_traces, compare_goals "
        "from public.member_score_settings where user_id = %s",
        (MEMBER_ID,),
    )
    return rows[0] if rows else None


async def test_a_member_with_no_row_gets_no_choice_both_switches_on_and_balanced(
    seeded: RealDb,
) -> None:
    view = await _mine(seeded)
    assert view["member"] is None
    assert (view["warn_traces"], view["compare_goals"]) == (True, True)
    assert view["weights"] == _preset_weights("balanced")
    assert view["preset"] == "balanced"


async def test_the_household_default_applies_to_a_member_without_a_row(
    seeded: RealDb,
) -> None:
    await _house_default(seeded, {"preset": "planet", "weights": None})
    view = await _mine(seeded)
    assert (view["weights"], view["preset"]) == (_preset_weights("planet"), "planet")
    # Another household is untouched.
    other = await _mine(seeded, OTHER_OWNER_ID)
    assert other["weights"] == _preset_weights("balanced")


async def test_a_member_s_own_choice_beats_the_household_default(
    seeded: RealDb,
) -> None:
    await _house_default(seeded, {"preset": "planet", "weights": None})
    await call(
        seeded, MEMBER_ID, "PATCH", _MINE,
        {"choice": {"preset": "health_first", "weights": None}},
    )  # fmt: skip
    assert (await _mine(seeded))["weights"] == _preset_weights("health_first")


async def test_updating_one_switch_keeps_the_choice_and_the_other_switch(
    seeded: RealDb,
) -> None:
    await call(
        seeded, MEMBER_ID, "PATCH", _MINE,
        {"choice": {"preset": "less_processed", "weights": None}, "compare_goals": False},
    )  # fmt: skip
    await call(seeded, MEMBER_ID, "PATCH", _MINE, {"warn_traces": False})
    assert _stored(seeded) == ("less_processed", None, False, False)
    await call(seeded, MEMBER_ID, "PATCH", _MINE, {"compare_goals": True})
    assert _stored(seeded) == ("less_processed", None, False, True)


async def test_a_switch_alone_on_a_member_with_no_row_stores_no_choice(
    seeded: RealDb,
) -> None:
    await _house_default(seeded, {"preset": "planet", "weights": None})
    await call(seeded, MEMBER_ID, "PATCH", _MINE, {"warn_traces": False})
    view = await _mine(seeded)
    assert view["warn_traces"] is False
    # The switch did not pin the member to Balanced: the default still applies.
    assert view["weights"] == _preset_weights("planet")
    assert view["member"] is None
    stored = _stored(seeded)
    assert stored is not None
    assert stored[0] == "household"


async def test_custom_weights_are_stored_and_a_zero_sum_custom_is_refused_unwritten(
    seeded: RealDb,
) -> None:
    weights = {"nutrition": 5, "processing": 5, "additives": 5, "environment": 85}
    await call(
        seeded, MEMBER_ID, "PATCH", _MINE, {"choice": {"preset": "custom", "weights": weights}}
    )  # fmt: skip
    assert (await _mine(seeded))["weights"] == weights
    zero = dict.fromkeys(weights, 0)
    refused = await call(
        seeded, MEMBER_ID, "PATCH", _MINE, {"choice": {"preset": "custom", "weights": zero}}
    )  # fmt: skip
    assert (refused.status_code, refused.json()["detail"]) == (
        422,
        "Give at least one part a weight above 0.",
    )
    bare = await call(
        seeded, OWNER_ID, "PUT", _HOUSE, {"choice": {"preset": "custom", "weights": None}}
    )  # fmt: skip
    assert bare.status_code == 422
    assert (await _mine(seeded))["weights"] == weights


async def test_the_viewer_s_preset_is_their_own_else_the_household_s_else_balanced(
    seeded: RealDb,
) -> None:
    assert (await _mine(seeded))["preset"] == "balanced"
    await _house_default(seeded, {"preset": "planet", "weights": None})
    assert (await _mine(seeded))["preset"] == "planet"
    custom = {"nutrition": 10, "processing": 0, "additives": 0, "environment": 0}
    await call(
        seeded, MEMBER_ID, "PATCH", _MINE, {"choice": {"preset": "custom", "weights": custom}}
    )  # fmt: skip
    assert (await _mine(seeded))["preset"] == "custom"


def _told(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The foods each write named to the recipes, one entry per call, in id order."""
    told: list[list[str]] = []

    async def noted(
        _actor: object, _household: str, ids: Any, *, refresh_fallbacks: bool = False
    ) -> None:
        told.append(sorted(i for i in ids if i))

    monkeypatch.setattr(recipe_follow, "after_food_write", noted)
    return told


async def test_every_food_write_tells_the_recipes_which_foods_changed(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    told = _told(monkeypatch)
    base = "/api/v1/foods"

    async def write(
        method: str, path: str, body: Any = None, status: int = 200
    ) -> list[list[str]]:
        res = await call(seeded, MEMBER_ID, method, f"{base}{path}", body)
        assert res.status_code == status, res.text
        sent, told[:] = list(told), []
        return sent

    # A rename and a refused edit change nothing a recipe makes.
    assert await write("PATCH", f"/foods/{EGGS}", {"name": "Hen eggs"}) == []
    refused = await call(
        seeded, MEMBER_ID, "PATCH", f"{base}/foods/{EGGS}", {"calories": -1}
    )
    assert refused.status_code == 422, refused.text
    assert told == []
    assert await write("PATCH", f"/foods/{EGGS}", {"calories": 150}) == [[EGGS]]
    # Taking a product off its plain food names both: recipes read the plain one.
    unlinked = await write("PATCH", f"/foods/{KIRKLAND}", {"generic_food_id": None})
    assert unlinked == [sorted([EGGS, KIRKLAND])]
    usual = await write("PUT", f"/foods/{EGGS}/usual-product", {"product_id": KIRKLAND})
    assert usual == [sorted([EGGS, KIRKLAND])]
    off = await write("DELETE", f"/foods/{EGGS}/products/{KIRKLAND}", status=204)
    assert off == [sorted([EGGS, KIRKLAND])]
    added = await write(
        "POST",
        "/usuals",
        {"from_product": {"product_id": KIRKLAND, "food_id": EGGS}},
        status=201,
    )
    assert added == [[EGGS]]
    assert await write("DELETE", f"/usuals/{EGGS}", status=204) == [[EGGS]]
    typed = await call(
        seeded,
        MEMBER_ID,
        "POST",
        f"{base}/foods/{EGGS}/products",
        {"new_product": {"name": "Farm eggs", "calories": 140}},
    )
    assert typed.status_code == 201, typed.text
    assert told == [sorted([EGGS, typed.json()["product_id"]])]
    told.clear()
    merged = await write("POST", "/merges", {"keep_id": MILK, "drop_id": LARGE_EGGS})
    assert merged == [sorted([MILK, LARGE_EGGS])]
    seeded.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "calories, protein_g, nutrition_source) values "
        "(%s, %s, 'food', 'Whole Milk', 'whole milk', 61, 3.2, 'manual')",
        (WHOLE_MILK, HOUSEHOLD_ID),
    )
    pair = await write(
        "POST",
        "/pair-merges",
        {"keep_id": MILK, "drop_id": WHOLE_MILK, "picks": {"calories": WHOLE_MILK}},
    )
    assert pair == [sorted([MILK, WHOLE_MILK])]


async def _catalog_rows(real: RealDb) -> dict[str, dict[str, Any]]:
    res = await call(real, MEMBER_ID, "GET", "/api/v1/foods/food-rows")
    assert res.status_code == 200, res.text
    return {row["id"]: row for row in res.json()["foods"]}


async def test_a_catalog_row_carries_the_food_s_effective_numbers_beside_its_own(
    held: RealDb,
) -> None:
    rows = await _catalog_rows(held)
    oats = rows[HELD_OATS]
    assert oats["calories"] is None
    assert oats["effective"]["calories"] == 379
    assert (oats["effective"]["protein_g"], oats["effective"]["fat_g"]) == (13, 6.5)
    assert oats["effective"]["product"] is None
    farm = rows[HELD_EGGS]
    assert (farm["calories"], farm["nutrition_source"]) == (None, None)
    assert farm["effective"]["calories"] == 143
    assert farm["effective"]["nutrition_source"] == "openfoodfacts"
    assert farm["effective"]["nutrition_basis"] == "100g"
    assert farm["effective"]["grams_per_each"] == 50
    assert farm["effective"]["product"] is None
    # A usual product's numbers are the food's effective ones; the row's own stay.
    eggs = rows[EGGS]
    assert (eggs["calories"], eggs["effective"]["calories"]) == (143, 150)
    assert eggs["effective"]["product"]["id"] == KIRKLAND


async def test_a_catalog_row_never_names_the_fallback_it_reads(held: RealDb) -> None:
    rows = await _catalog_rows(held)
    for food in (HELD_OATS, HELD_EGGS):
        row = rows[food]
        assert row["effective"]["calories"] is not None
        assert not {key for key in row if "fallback" in key}
        assert row["usual_product_id"] is None
        assert row["effective"]["product"] is None
    farm = json.dumps(rows[HELD_EGGS])
    for named in ("Free Range Eggs", "Happy Hens", "0123456789012"):
        assert named not in farm


async def test_every_read_of_a_food_lists_the_allergens_of_the_fallback_its_numbers_come_from(
    held: RealDb,
) -> None:
    document = {**EGG_OFF, "allergens_tags": ["en:milk", "en:gluten", "fr:lait"]}
    held.execute(
        "update public.foods set allergens = array['fish', 'milk']::text[], "
        "fallback_off = %s::jsonb where id = %s",
        (json.dumps(document), HELD_EGGS),
    )
    expected = ["fish", "milk", "wheat"]
    # The food page and the tool both answer the joined list; the row's own stays its own.
    detail = await call(held, MEMBER_ID, "GET", f"/api/v1/foods/foods/{HELD_EGGS}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["effective"]["allergens"] == expected
    assert detail.json()["allergens"] == ["fish", "milk"]
    tool = await call_tool(OWNER, "get_food", {"food_id": HELD_EGGS})
    assert tool.get("isError") is not True, tool
    assert tool["structuredContent"]["effective"]["allergens"] == expected
    assert tool["structuredContent"]["allergens"] == ["fish", "milk"]
    # The catalog's row, listed or fetched on its own.
    rows = await _catalog_rows(held)
    assert rows[HELD_EGGS]["effective"]["allergens"] == expected
    assert rows[HELD_EGGS]["allergens"] == ["fish", "milk"]
    # A food with no fallback reads its own list alone, and the fallback's product is never written.
    assert rows[HELD_OATS]["effective"]["allergens"] == rows[HELD_OATS]["allergens"]
    stored = held.scalar(
        "select allergens::text from public.foods where id = %s", (HELD_EGGS,)
    )
    assert stored == "{fish,milk}"


async def test_a_catalog_row_says_when_a_food_still_needs_its_macros(
    held: RealDb,
) -> None:
    rows = await _catalog_rows(held)
    needs = {food: rows[food]["needs_macros"] for food in rows}
    # One to three macros, or none, and no fallback to fill them.
    for food in (HELD_HALF, HELD_BARE, LARGE_EGGS, EGGS, MILK):
        assert needs[food] is True, food
    # All four, through a fallback or the food's own row; a supply needs none.
    for food in (HELD_OATS, HELD_EGGS, HELD_QUAKER, HELD_FOIL):
        assert needs[food] is False, food


async def test_a_food_with_no_stored_fallback_reads_the_same_in_the_catalog(
    held: RealDb,
) -> None:
    rows = await _catalog_rows(held)
    for food in (EGGS, MILK, HELD_HALF, HELD_BARE, HELD_FOIL, LARGE_EGGS):
        row = rows[food]
        effective = row["effective"]
        # Own numbers, unless a usual product speaks for the food.
        if food != EGGS:
            for key in ("calories", "protein_g", "carbs_g", "fat_g"):
                assert effective[key] == row[key], (food, key)


async def test_a_catalog_row_scores_the_food_its_numbers_come_from(
    held: RealDb,
) -> None:
    held.execute(
        "update public.foods set nutriscore_grade = 'a', nova_group = 1, "
        "additives_tags = '{}', off_quality_fetched_at = now() where id = %s",
        (HELD_QUAKER,),
    )
    rows = await _catalog_rows(held)
    scored = (rows[HELD_QUAKER]["score"], rows[HELD_QUAKER]["score_label"])
    assert scored[0] is not None
    # Oats has no quality of its own: it reads its fallback product's.
    assert (rows[HELD_OATS]["score"], rows[HELD_OATS]["score_label"]) == scored
    # A food with no stored fallback and no quality still has none.
    assert rows[HELD_BARE]["score"] is None


async def test_a_product_page_scores_a_plain_food_by_the_fallback_its_numbers_come_from(
    held: RealDb,
) -> None:
    held.execute(
        "update public.foods set nutriscore_grade = 'a', nova_group = 1, "
        "additives_tags = '{}', off_quality_fetched_at = now() where id = %s",
        (HELD_QUAKER,),
    )
    rows = await _catalog_rows(held)
    expected = (rows[HELD_OATS]["score"], rows[HELD_OATS]["score_label"])
    assert expected[0] is not None
    res = await call(
        held, MEMBER_ID, "GET", f"/api/v1/foods/foods/{HELD_OATS}/product-page"
    )
    assert res.status_code == 200, res.text
    shown = res.json()["food"]
    # The page and the catalog agree, and neither names the fallback product.
    assert (shown["score"], shown["score_label"]) == expected
    assert "fallback_product_id" not in shown
    assert "Quaker" not in res.text


async def test_an_unreadable_stored_fallback_reads_as_none_and_the_catalog_still_answers(
    held: RealDb,
) -> None:
    # Farm Eggs keeps a number of five thousand digits (more than Python reads from
    # JSON), Cream one that rounds to infinity: each reads as no fallback, and every
    # other food, and every catalog read, goes on as before.
    held.execute(
        'update public.foods set fallback_off = (\'{"nutriments": '
        "{\"energy-kcal_100g\": ' || repeat('1', 5000) || ', \"proteins_100g\": 1, "
        '"carbohydrates_100g": 2, "fat_100g": 3}}\')::jsonb where id = %s',
        (HELD_EGGS,),
    )
    held.execute(
        'update public.foods set fallback_off = \'{"nutriments": '
        '{"energy-kcal_100g": 1.7e308, "proteins_100g": 1, "carbohydrates_100g": 2, '
        '"fat_100g": 3}}\'::jsonb where id = %s',
        (HELD_CREAM,),
    )
    rows = await _catalog_rows(held)
    for food in (HELD_EGGS, HELD_CREAM):
        assert rows[food]["effective"]["calories"] is None, food
        assert rows[food]["needs_macros"] is True, food
    assert rows[HELD_OATS]["effective"]["calories"] == 379
    for food in (HELD_EGGS, HELD_CREAM, HELD_OATS):
        one = await call(held, MEMBER_ID, "GET", f"/api/v1/foods/foods/{food}")
        assert one.status_code == 200, one.text
    listed = await call(held, MEMBER_ID, "GET", "/api/v1/foods/foods")
    assert listed.status_code == 200, listed.text


async def test_a_food_held_by_a_fallback_product_answers_its_numbers_wherever_a_food_record_is_read(
    cheese: RealDb,
) -> None:
    # Oats has no usual and no numbers of its own; Cheese has a usual with no
    # nutrients and three macros of its own. Both read their fallback product's.
    oats_numbers = (379, 13, 68, 6.5)
    cheese_numbers = (410, 25, 1.3, 33)

    def numbers(record: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(record[k] for k in ("calories", "protein_g", "carbs_g", "fat_g"))

    listed = await call(cheese, MEMBER_ID, "GET", "/api/v1/foods/foods?limit=100")
    assert listed.status_code == 200, listed.text
    rows = {row["id"]: row for row in listed.json()["foods"]}
    assert numbers(rows[HELD_OATS]) == oats_numbers
    assert numbers(rows[CHEESE]) == cheese_numbers
    assert rows[CHEESE]["nutrition_source"] == "manual"
    assert rows[CHEESE]["usual_product_id"] is not None

    for food, expected in ((HELD_OATS, oats_numbers), (CHEESE, cheese_numbers)):
        patched = await call(
            cheese, MEMBER_ID, "PATCH", f"/api/v1/foods/foods/{food}", {"brand": "Own"}
        )
        assert patched.status_code == 200, patched.text
        assert numbers(patched.json()) == expected, food
        upserted = await call_tool(
            OWNER, "upsert_food", {"food_id": food, "brand": "Two"}
        )
        assert upserted.get("isError") is not True, upserted
        assert numbers(upserted["structuredContent"]) == expected, food
    assert CHEDDAR not in json.dumps(rows[CHEESE])


async def test_the_catalog_s_archived_rows_carry_their_effective_numbers_and_need_flag(
    held: RealDb,
) -> None:
    held.execute(
        "update public.foods set archived_at = now() where id in (%s, %s)",
        (HELD_OATS, HELD_BARE),
    )
    res = await call(
        held,
        MEMBER_ID,
        "GET",
        f"/api/v1/foods/food-rows?also={HELD_OATS}&also={HELD_BARE}",
    )
    assert res.status_code == 200, res.text
    extra = {row["id"]: row for row in res.json()["extra"]}
    assert set(extra) == {HELD_OATS, HELD_BARE}
    # Oats reads its fallback product's numbers, Bare has none: both say so.
    assert extra[HELD_OATS]["calories"] is None
    assert extra[HELD_OATS]["effective"]["calories"] == 379
    assert extra[HELD_OATS]["needs_macros"] is False
    assert extra[HELD_BARE]["effective"]["calories"] is None
    assert extra[HELD_BARE]["needs_macros"] is True


# ---- the lock plan of an edit that can move a fallback


async def test_an_edit_that_can_move_a_fallback_holds_the_plain_food_and_every_product_first(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The edit of a product's numbers can change the pick of its plain food, and
    storing a pick takes a key lock on the product it names: the plain food and each
    live product of it are taken with the edited one in the first lock step, in id
    order, never when the pick is written."""
    plain, edited, sibling = (str(uuid.uuid4()) for _ in range(3))
    for food, name, parent in (
        (plain, "Test rice", None),
        (edited, "Test rice brand A", plain),
        (sibling, "Test rice brand B", plain),
    ):
        seeded.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "generic_food_id, calories, protein_g, carbs_g, fat_g, nutrition_source) "
            "values (%s, %s, 'food', %s, lower(%s), %s, 130, 3, 28, 1, 'manual')",
            (food, HOUSEHOLD_ID, name, name, parent),
        )
    steps: list[dict[str, str]] = []
    original = FoodsStore.lock_foods

    async def traced(
        store: FoodsStore, household_id: str, modes: Any
    ) -> dict[str, bool]:
        steps.append(dict(modes))
        return await original(store, household_id, modes)

    monkeypatch.setattr(FoodsStore, "lock_foods", traced)
    res = await call(
        seeded, MEMBER_ID, "PATCH", f"/api/v1/foods/foods/{edited}", {"calories": 140}
    )
    assert res.status_code == 200, res.text
    first = steps[0]
    assert first[plain] == "no key update"
    assert first[edited] == "no key update"
    assert first[sibling] == "key share"


# ============================================================================
# The barcode routes that only open or file a barcode (``/barcode-opens``,
# ``/barcode-resolutions``, ``/barcode-foods``) are not checked while ``strict-macros``
# is on: a product Open Food Facts knows without numbers still opens, and a barcode still
# files under a food made by hand. The food is checked where it is used (a log, an add, a
# usual), not where it is named.
# ============================================================================

BARCODE = "4006381333931"
BY_HAND = "00000012"


@pytest.fixture
def a_product_without_numbers(
    real_db: RealDb, monkeypatch: pytest.MonkeyPatch
) -> RealDb:
    """Open Food Facts knows ``BARCODE``, with no nutrition at all."""
    seed_household(real_db)
    seed_macro_foods(real_db)

    async def lookup(_code: str) -> dict[str, Any]:
        return {
            "name": "Mystery Spread",
            "brand": "Acme",
            "per_100": None,
            "nutrition_basis": "100g",
            "serving": "100g",
        }

    monkeypatch.setattr(food_source, "lookup_barcode", lookup)
    return real_db


async def post(real: RealDb, path: str, body: dict[str, Any]) -> Any:
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.post(f"/api/v1/foods{path}", json=body)


def numbers_of(real: RealDb, food_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select calories, protein_g, carbs_g, fat_g from public.foods where id = %s",
        (food_id,),
    )[0]


@pytest.mark.usefixtures("a_product_without_numbers")
@pytest.mark.parametrize("strict", [False, True])
async def test_opening_a_barcode_open_food_facts_knows_without_numbers_still_opens(
    real_db: RealDb, strict: bool
) -> None:
    set_strict_macros(real_db, strict)
    res = await post(real_db, "/barcode-opens", {"barcode": BARCODE})
    assert res.status_code == 200, res.text
    opened = res.json()
    assert opened["outcome"] == "food"
    assert numbers_of(real_db, opened["food_id"]) == (None, None, None, None)


@pytest.mark.usefixtures("a_product_without_numbers")
@pytest.mark.parametrize("strict", [False, True])
async def test_resolving_a_barcode_answers_the_food_without_numbers(
    real_db: RealDb, strict: bool
) -> None:
    set_strict_macros(real_db, strict)
    res = await post(real_db, "/barcode-resolutions", {"barcode": BARCODE})
    assert res.status_code == 200, res.text
    assert numbers_of(real_db, res.json()["food_id"]) == (None, None, None, None)


@pytest.mark.usefixtures("a_product_without_numbers")
@pytest.mark.parametrize("strict", [False, True])
async def test_a_barcode_files_under_a_food_made_by_hand_without_numbers(
    real_db: RealDb, strict: bool
) -> None:
    set_strict_macros(real_db, strict)
    res = await post(real_db, "/barcode-foods", {"barcode": BY_HAND, "name": "Jam"})
    assert res.status_code == 200, res.text
    assert res.json()["barcode"] == BY_HAND
    assert numbers_of(real_db, res.json()["food_id"]) == (None, None, None, None)


# ---- the Saved edit that files a food and types its numbers is one edit

RICE_ID = "00000000-0000-4000-8000-0e0000000001"
TEA_ID = "00000000-0000-4000-8000-0e0000000004"
CLEARED = {"calories": None, "protein_g": None, "carbs_g": None, "fat_g": None}
TYPED = {"calories": 1, "protein_g": 0, "carbs_g": 0.2, "fat_g": 0}


@pytest.fixture
def tea_that_falls_back(real_db: RealDb) -> RealDb:
    """Tea reads all four macros from an Open Food Facts product it falls back to, and
    holds none of its own; Rice has all four."""
    seed_household(real_db)
    seed_macro_foods(real_db)
    document = {
        "product_name": "Cheddar",
        "nutriments": {
            "energy-kcal_100g": 410,
            "proteins_100g": 25,
            "carbohydrates_100g": 1.3,
            "fat_100g": 33,
        },
    }
    real_db.execute(
        "update public.foods set fallback_off_code = '0123456789012', "
        "fallback_off = %s::jsonb where id = %s",
        (json.dumps(document), TEA_ID),
    )
    return real_db


async def patch_tea(real: RealDb, body: dict[str, Any]) -> Any:
    return await call(real, OWNER_ID, "PATCH", f"/api/v1/foods/foods/{TEA_ID}", body)


@pytest.mark.parametrize("strict", [False, True], ids=["flag-off", "flag-on"])
async def test_one_edit_that_files_a_food_and_types_its_four_numbers_goes_through(
    tea_that_falls_back: RealDb, strict: bool
) -> None:
    real = tea_that_falls_back
    set_strict_macros(real, strict)
    res = await patch_tea(real, {"generic_food_id": RICE_ID, **TYPED})
    assert res.status_code == 200, res.text
    assert [float(n) for n in numbers_of(real, TEA_ID)] == [1, 0, 0.2, 0]
    assert (
        real.scalar(
            "select generic_food_id::text from public.foods where id = %s", (TEA_ID,)
        )
        == RICE_ID
    )


async def test_an_edit_that_files_a_food_without_giving_all_four_is_refused_whole(
    tea_that_falls_back: RealDb,
) -> None:
    real = tea_that_falls_back
    set_strict_macros(real, True)
    before = table_state(real)
    res = await patch_tea(real, {"generic_food_id": RICE_ID, "calories": 1})
    assert res.status_code == 409, res.text
    assert res.json()["code"] == "last_numbers"
    assert table_state(real) == before


async def test_an_edit_that_files_a_food_over_its_fallback_is_refused_with_the_flag_on(
    tea_that_falls_back: RealDb,
) -> None:
    """Nothing typed: the filing alone would lose the numbers the food reads. Passes
    before: the refusal that stays."""
    real = tea_that_falls_back
    set_strict_macros(real, True)
    before = table_state(real)
    res = await patch_tea(real, {"generic_food_id": RICE_ID})
    assert res.status_code == 409, res.text
    assert table_state(real) == before


async def test_an_edit_that_files_a_food_and_types_only_some_numbers_works_with_the_flag_off(
    tea_that_falls_back: RealDb,
) -> None:
    """Passes before: nothing is checked with the flag off, and the writes keep their
    order."""
    real = tea_that_falls_back
    set_strict_macros(real, False)
    res = await patch_tea(real, {"generic_food_id": RICE_ID, "calories": 1})
    assert res.status_code == 200, res.text
    assert numbers_of(real, TEA_ID)[1:] == (None, None, None)
    assert numbers_of(real, TEA_ID)[0] == 1


@pytest.mark.parametrize(
    "extra", [{}, {"archived": False}], ids=["plain", "archived-false"]
)
async def test_clearing_the_last_numbers_over_rest_is_a_409_whatever_else_the_body_holds(
    real_db: RealDb, extra: dict[str, Any]
) -> None:
    seed_household(real_db)
    seed_macro_foods(real_db)
    set_strict_macros(real_db, True)
    before = table_state(real_db)
    res = await call(
        real_db,
        OWNER_ID,
        "PATCH",
        f"/api/v1/foods/foods/{RICE_ID}",
        {**CLEARED, **extra},
    )
    assert res.status_code == 409, res.text
    assert res.json()["code"] == "last_numbers"
    assert table_state(real_db) == before


@pytest.mark.parametrize("strict", [False, True], ids=["flag-off", "flag-on"])
async def test_a_saved_edit_over_a_macro_s_limit_is_a_422_that_writes_nothing(
    real_db: RealDb, strict: bool
) -> None:
    seed_household(real_db)
    seed_macro_foods(real_db)
    set_strict_macros(real_db, strict)
    before = table_state(real_db)
    path = f"/api/v1/foods/foods/{RICE_ID}"
    res = await call(real_db, OWNER_ID, "PATCH", path, {"calories": 99999})
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "invalid_input"
    assert "calories" in res.json()["detail"]
    assert "20000" in res.json()["detail"]
    assert table_state(real_db) == before
    res = await call(real_db, OWNER_ID, "PATCH", path, {"calories": 20000})
    assert res.status_code == 200, res.text
    assert numbers_of(real_db, RICE_ID)[0] == 20000


# ---- every refusal a route answers is one the contract declares

PASTA_ID = "00000000-0000-4000-8000-0e0000000003"
HONEY_ID = "00000000-0000-4000-8000-0e0000000007"
LOCAL_HONEY_ID = "00000000-0000-4000-8000-0e0000000008"
FOODS = "/api/v1/foods"
# (method, path, body, status, code): each is a write the strict-macros check refuses.
# Rice has all four numbers, Honey only through Local Honey, Tea only through the Open
# Food Facts product it falls back to, and Pasta only its calories.
DECLARED_REFUSALS = [
    ("PATCH", f"{FOODS}/foods/{RICE_ID}", CLEARED, 409, "last_numbers"),
    ("PATCH", f"{FOODS}/foods/{RICE_ID}", {"protein_g": None}, 400, "needs_macros"),
    ("PATCH", f"{FOODS}/foods/{TEA_ID}", {"generic_food_id": RICE_ID}, 409, "last_numbers"),
    ("PATCH", f"{FOODS}/foods/{LOCAL_HONEY_ID}", {"archived": True}, 409, "last_product_numbers"),
    ("POST", f"{FOODS}/saved-archives", {"food_ids": [LOCAL_HONEY_ID]}, 409, "last_product_numbers"),
    ("PUT", f"{FOODS}/foods/{RICE_ID}/usual-product", {"product_id": TEA_ID}, 409, "last_numbers"),
    ("PUT", f"{FOODS}/foods/{RICE_ID}/usual-product", {"product_id": PASTA_ID}, 400, "needs_macros"),
    ("POST", f"{FOODS}/foods/{RICE_ID}/products", {"product_id": TEA_ID}, 409, "last_numbers"),
    ("POST", f"{FOODS}/foods/{RICE_ID}/products", {"product_id": PASTA_ID}, 400, "needs_macros"),
    ("DELETE", f"{FOODS}/foods/{HONEY_ID}/products/{LOCAL_HONEY_ID}", None, 409, "last_product_numbers"),
    ("DELETE", f"{FOODS}/usuals/{HONEY_ID}", None, 409, "last_product_numbers"),
    ("POST", f"{FOODS}/usuals", {"from_product": {"product_id": TEA_ID, "food_id": RICE_ID}}, 409, "last_numbers"),
    ("POST", f"{FOODS}/usuals", {"from_product": {"product_id": PASTA_ID, "food_id": RICE_ID}}, 400, "needs_macros"),
]  # fmt: skip


def declared_statuses(real: RealDb, method: str, path: str) -> set[str]:
    """What the contract says ``method`` ``path`` can answer, as the status codes."""
    spec = auth_app(real).openapi()
    for template, item in spec["paths"].items():
        pattern = "^" + re.sub(r"\{[^}]+\}", "[^/]+", template) + "$"
        if re.match(pattern, path):
            return set(item[method.lower()]["responses"])
    raise AssertionError(f"{method} {path} is not in the contract")


@pytest.mark.parametrize(
    ("method", "path", "body", "status", "code"),
    DECLARED_REFUSALS,
    ids=[
        f"{m}-{p.removeprefix(FOODS)[:48]}-{c}" for m, p, _, _, c in DECLARED_REFUSALS
    ],
)
async def test_every_refusal_of_the_numbers_check_is_a_status_the_route_declares(
    tea_that_falls_back: RealDb,
    method: str,
    path: str,
    body: Any,
    status: int,
    code: str,
) -> None:
    real = tea_that_falls_back
    set_strict_macros(real, True)
    before = table_state(real)
    res = await call(real, OWNER_ID, method, path, body)
    assert (res.status_code, res.json()["code"]) == (status, code), res.text
    assert str(status) in declared_statuses(real, method, path), (
        f"{method} {path} answers {status} {code}, which its contract does not declare"
    )
    assert table_state(real) == before


# ============================================================================
# The lock races: each write that checks a food's numbers against each write that takes
# the same rows, on real Postgres with ``strict-macros`` on (``race_pairs`` names the
# pairs, ``race_pair`` says how they meet). This file runs a quarter of them; the kitchen, nutrition and recipes route tests run the rest.
# ============================================================================

SHARE = race_pairs(1)


@pytest.mark.parametrize(("first", "second"), SHARE, ids=[f"{a}-{b}" for a, b in SHARE])
async def test_two_checked_writes_never_lose_a_lock_race(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch, first: str, second: str
) -> None:
    await race_pair(kitchen, monkeypatch, first, second)


# ============================================================================
# A plain food's ingredient: the search and the person's choice (an entry of OFF's
# ingredients taxonomy, ``off_concepts``).
# ============================================================================

CONCEPTS = "/api/v1/foods/concepts"
CONCEPT_ID = "en:egg"

# (id, English name, folded name, folded slug): the folded forms as a load stores them.
_ROUTE_CONCEPTS: list[tuple[str, str | None, str, str]] = [
    ("en:egg", "Egg", "egg", "egg"),
    ("en:egg-white", "Egg white", "egg white", "egg white"),
    ("en:egg-yolk", "Egg yolk", "egg yolk", "egg yolk"),
    ("en:eggplant", "Aubergine", "aubergin", "eggplant"),
    ("en:oat", "Oat", "oat", "oat"),
    ("en:oat-flakes", "Oat flakes", "oat flake", "oat flake"),
    ("en:black-pepper", None, "black pepper", "black pepper"),
    ("en:100-percent_juice", "100% juice", "100 juice", "100 percent juice"),
    ("en:a_b", "A_B stock", "a b stock", "a b stock"),
    ("en:back\\slash", "Back\\slash", "back slash", "back slash"),
]


def _route_concepts(real: RealDb) -> None:
    real.execute("delete from public.off_concepts")
    for concept_id, name_en, folded, slug in _ROUTE_CONCEPTS:
        real.execute(
            "insert into public.off_concepts (id, name_en, folded, folded_slug, parents) "
            "values (%s, %s, %s, %s, '{}')",
            (concept_id, name_en, folded, slug),
        )


def _concept_of(real: RealDb, food_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select concept, concept_source from public.foods where id = %s", (food_id,)
    )[0]


async def _put_concept(real: RealDb, person: str, food_id: str, concept: Any) -> Any:
    return await call(
        real,
        person,
        "PUT",
        f"/api/v1/foods/foods/{food_id}/concept",
        {"concept": concept},
    )


@pytest.mark.parametrize("person", [OWNER_ID, ADMIN_ID, MEMBER_ID], ids=["owner", "admin", "member"])  # fmt: skip
async def test_every_member_sets_a_plain_foods_ingredient_and_the_answer_is_its_food_row(
    seeded: RealDb, person: str
) -> None:
    _route_concepts(seeded)

    res = await _put_concept(seeded, person, LARGE_EGGS, CONCEPT_ID)

    assert res.status_code == 200, res.text
    answer = res.json()
    assert answer["id"] == LARGE_EGGS
    assert answer["concept"] == {"id": "en:egg", "name": "Egg"}
    assert _concept_of(seeded, LARGE_EGGS) == ("en:egg", "person")


async def test_clearing_a_foods_ingredient_answers_a_row_with_none(
    seeded: RealDb,
) -> None:
    _route_concepts(seeded)
    await _put_concept(seeded, OWNER_ID, LARGE_EGGS, CONCEPT_ID)

    res = await _put_concept(seeded, OWNER_ID, LARGE_EGGS, None)

    assert res.status_code == 200, res.text
    assert res.json()["concept"] is None
    assert _concept_of(seeded, LARGE_EGGS) == (None, "person")


async def test_an_entry_with_no_english_name_is_shown_by_its_slug(
    seeded: RealDb,
) -> None:
    _route_concepts(seeded)

    res = await _put_concept(seeded, OWNER_ID, LARGE_EGGS, "en:black-pepper")

    assert res.json()["concept"] == {"id": "en:black-pepper", "name": "black pepper"}


@pytest.mark.parametrize("person", [OWNER_ID, ADMIN_ID, MEMBER_ID], ids=["owner", "admin", "member"])  # fmt: skip
async def test_setting_an_ingredient_needs_the_right_to_edit_foods_and_nothing_is_written(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch, person: str
) -> None:
    from foodable_api.core import permissions

    _route_concepts(seeded)
    held = {
        role: tuple(a for a in actions if a != "food.edit")
        for role, actions in permissions.ROLE_ACTIONS.items()
    }
    monkeypatch.setattr(permissions, "ROLE_ACTIONS", held)
    before = table_state(seeded)

    res = await _put_concept(seeded, person, LARGE_EGGS, CONCEPT_ID)

    assert res.status_code == 403, res.text
    assert res.json()["code"] == "forbidden"
    assert table_state(seeded) == before


async def test_setting_an_ingredient_on_a_food_that_is_gone_is_a_404(
    seeded: RealDb,
) -> None:
    _route_concepts(seeded)
    # The control: the route sets it on the live food, so a 404 below is its answer.
    live = await _put_concept(seeded, OWNER_ID, LARGE_EGGS, CONCEPT_ID)
    assert live.status_code == 200, live.text
    assert live.json()["concept"] == {"id": CONCEPT_ID, "name": "Egg"}
    seeded.execute(
        "update public.foods set archived_at = now() where id = %s", (LARGE_EGGS,)
    )
    for food_id in (LARGE_EGGS, str(uuid.uuid4()), ELSEWHERE):
        res = await _put_concept(seeded, OWNER_ID, food_id, CONCEPT_ID)
        assert res.status_code == 404, res.text
        assert res.json()["code"] == "not_found"


@pytest.mark.parametrize(
    "unknown",
    [
        "en:no-such-thing",
        # Near misses of an entry the taxonomy has ("en:egg"): only its exact id is one.
        "EN:EGG",
        "en:Egg",
        " en:egg",
        "en:egg ",
        "egg",
        "Egg",
        "fr:egg",
        "en:",
        "en:eg%",
        "en:eg_",
        "en:egg' or 'a' = 'a",
        "",
    ],
)
async def test_an_ingredient_not_in_the_taxonomy_is_a_400_and_nothing_is_written(
    seeded: RealDb, unknown: str
) -> None:
    _route_concepts(seeded)
    before = table_state(seeded)

    res = await _put_concept(seeded, OWNER_ID, LARGE_EGGS, unknown)

    assert res.status_code == 400, res.text
    assert res.json()["code"] == "unknown_concept"
    assert table_state(seeded) == before


async def test_a_product_has_no_ingredient_to_set(seeded: RealDb) -> None:
    _route_concepts(seeded)
    before = table_state(seeded)

    res = await _put_concept(seeded, OWNER_ID, KIRKLAND, CONCEPT_ID)

    assert res.status_code == 400, res.text
    assert res.json()["code"] == "not_a_plain_food"
    assert table_state(seeded) == before


@pytest.mark.parametrize("body", [{}, {"concept": 5}, {"concept": ["en:egg"]}, None])
async def test_the_body_of_an_ingredient_choice_must_say_the_ingredient_or_null(
    seeded: RealDb, body: Any
) -> None:
    _route_concepts(seeded)
    before = table_state(seeded)

    res = await call(
        seeded, OWNER_ID, "PUT", f"/api/v1/foods/foods/{LARGE_EGGS}/concept", body
    )

    assert res.status_code == 422, res.text
    assert table_state(seeded) == before


@pytest.mark.parametrize("concept", ["en:egg\u0000", "\u0000", "en:\u0000egg"])
async def test_an_ingredient_choice_with_a_nul_byte_is_a_422_and_nothing_is_written(
    seeded: RealDb, concept: str
) -> None:
    _route_concepts(seeded)
    before = table_state(seeded)

    res = await _put_concept(seeded, OWNER_ID, LARGE_EGGS, concept)

    assert res.status_code == 422, res.text
    assert "Text cannot hold a NUL character" in res.text
    assert table_state(seeded) == before


async def test_a_search_of_the_ingredients_with_a_nul_byte_is_a_422(
    seeded: RealDb,
) -> None:
    _route_concepts(seeded)

    res = await call(seeded, OWNER_ID, "GET", f"{CONCEPTS}?q=eg%00g")

    assert res.status_code == 422, res.text
    assert "Text cannot hold a NUL character" in res.text


async def _catalog_row(real: RealDb, food_id: str) -> dict[str, Any]:
    """The food as the Saved foods list sends it (``/foods/food-rows`` reads the same
    catalog the Saved foods view does)."""
    res = await call(real, OWNER_ID, "GET", "/api/v1/foods/food-rows")
    assert res.status_code == 200, res.text
    return next(r for r in res.json()["foods"] if r["id"] == food_id)


_UNSCORED = ("score", "score_label")


async def test_the_answer_of_an_ingredient_choice_is_the_row_the_saved_foods_list_sends(
    seeded: RealDb,
) -> None:
    """Whatever the choice leaves the food reading, the answer carries the same
    ``effective`` numbers and ``needs_macros`` as the list does, set or cleared."""
    _route_concepts(seeded)
    document = {
        "product_name": "Large eggs",
        "nutriments": {
            "energy-kcal_100g": 143,
            "proteins_100g": 12.6,
            "carbohydrates_100g": 1,
            "fat_100g": 10,
        },
    }
    seeded.execute(
        "insert into public.off_products (code, product, last_modified_t, concept) "
        "values ('0001', %s::jsonb, 1, 'en:egg')",
        (json.dumps(document),),
    )
    seeded.execute(
        "update public.foods set concept = 'en:egg', concept_source = 'name', "
        "fallback_off_code = '0001', fallback_off = %s::jsonb where id = %s",
        (json.dumps(document), LARGE_EGGS),
    )
    asked: list[Any] = ["en:egg", "en:oat", None]
    answer: dict[str, Any] = {}
    for concept in asked:
        res = await _put_concept(seeded, OWNER_ID, LARGE_EGGS, concept)
        assert res.status_code == 200, res.text
        answer = res.json()
        listed = await _catalog_row(seeded, LARGE_EGGS)
        assert answer["effective"] == listed["effective"], concept
        assert answer["needs_macros"] == listed["needs_macros"], concept
        assert {k: v for k, v in answer.items() if k not in _UNSCORED} == {
            k: v for k, v in listed.items() if k not in _UNSCORED
        }, concept
    # Cleared, the food reads nothing now: the answer says it needs its numbers.
    assert answer["needs_macros"] is True
    assert answer["effective"]["calories"] is None


async def test_with_strict_macros_an_ingredient_choice_that_leaves_no_numbers_is_a_409(
    seeded: RealDb,
) -> None:
    _route_concepts(seeded)
    document = {
        "product_name": "Large eggs",
        "nutriments": {
            "energy-kcal_100g": 143,
            "proteins_100g": 12.6,
            "carbohydrates_100g": 1,
            "fat_100g": 10,
        },
    }
    seeded.execute(
        "insert into public.off_products (code, product, last_modified_t, concept) "
        "values ('0001', %s::jsonb, 1, 'en:egg')",
        (json.dumps(document),),
    )
    seeded.execute(
        "update public.foods set concept = 'en:egg', concept_source = 'name', "
        "fallback_off_code = '0001', fallback_off = %s::jsonb where id = %s",
        (json.dumps(document), LARGE_EGGS),
    )
    set_strict_macros(seeded, True)
    before = table_state(seeded)

    res = await _put_concept(seeded, OWNER_ID, LARGE_EGGS, "en:oat")

    assert res.status_code == 409, res.text
    assert res.json()["code"] == "last_numbers"
    assert table_state(seeded) == before
    assert "409" in declared_statuses(
        seeded, "PUT", f"/api/v1/foods/foods/{LARGE_EGGS}/concept"
    )


# ---- the search of the taxonomy


async def _search(real: RealDb, q: str, person: str = OWNER_ID) -> Any:
    token = await create_session(person, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.get(CONCEPTS, params={"q": q})


def _ids(res: Any) -> list[str]:
    return [c["id"] for c in res.json()["concepts"]]


@pytest.mark.parametrize("person", [OWNER_ID, ADMIN_ID, MEMBER_ID], ids=["owner", "admin", "member"])  # fmt: skip
async def test_every_member_searches_the_ingredients_by_name_and_gets_id_and_name(
    seeded: RealDb, person: str
) -> None:
    _route_concepts(seeded)

    res = await _search(seeded, "egg", person)

    assert res.status_code == 200, res.text
    assert res.json()["concepts"][0] == {"id": "en:egg", "name": "Egg"}
    assert set(_ids(res)) == {"en:egg", "en:egg-white", "en:egg-yolk", "en:eggplant"}


async def test_the_search_finds_an_entry_by_its_slug_and_by_the_name_folded_as_a_food_is(
    seeded: RealDb,
) -> None:
    _route_concepts(seeded)

    assert "en:eggplant" in _ids(await _search(seeded, "eggplant"))
    # An entry with no English name is found, and shown, by its slug.
    pepper = await _search(seeded, "black pepper")
    assert pepper.json()["concepts"] == [
        {"id": "en:black-pepper", "name": "black pepper"}
    ]
    # Plurals fold, as they do in a food's name.
    assert _ids(await _search(seeded, "Oat flakes"))[0] == "en:oat-flakes"
    assert "en:oat" in _ids(await _search(seeded, "OATS"))


async def test_the_search_trims_its_text_and_asks_for_two_to_a_hundred_characters(
    seeded: RealDb,
) -> None:
    _route_concepts(seeded)

    assert _ids(await _search(seeded, "   egg   ")) == _ids(
        await _search(seeded, "egg")
    )
    for refused in ("", " ", "e", "  e  ", "x" * 101, " " * 5 + "e"):
        res = await _search(seeded, refused)
        assert res.status_code == 400, (refused, res.text)
        assert res.json()["code"] == "bad_request"
    assert (await _search(seeded, "eg")).status_code == 200
    assert (await _search(seeded, "x" * 100)).status_code == 200
    # No text at all is no search.
    res = await call(seeded, OWNER_ID, "GET", CONCEPTS)
    assert res.status_code == 400, res.text
    assert res.json()["code"] == "bad_request"


@pytest.mark.parametrize(
    ("q", "found"),
    [
        ("%%", []),
        ("__", []),
        ("e%%", []),
        ("e_g", []),
        ("e%g", []),
        ("100%", ["en:100-percent_juice"]),
        ("a_b", ["en:a_b"]),
        ("k\\s", ["en:back\\slash"]),
        # Two characters whose fold is one: only the name's own pattern is searched.
        ("k\\", ["en:back\\slash"]),
        ("'; drop table public.off_concepts; --", []),
    ],
)
async def test_percent_underscore_and_backslash_in_the_search_are_text_never_a_pattern(
    seeded: RealDb, q: str, found: list[str]
) -> None:
    _route_concepts(seeded)

    res = await _search(seeded, q)

    assert res.status_code == 200, res.text
    assert _ids(res) == found
    assert seeded.scalar("select count(*) from public.off_concepts") == len(
        _ROUTE_CONCEPTS
    )


async def test_the_search_answers_at_most_twenty_in_an_order_that_never_changes(
    seeded: RealDb,
) -> None:
    # Made in the reverse of the order they are asked for, so only the id sorts them.
    for n in reversed(range(35)):
        seeded.execute(
            "insert into public.off_concepts (id, name_en, folded, folded_slug, parents) "
            "values (%s, %s, %s, %s, '{}')",
            (f"en:rice-{n:02}", f"Rice {n:02}", f"rice {n:02}", f"rice {n:02}"),
        )

    first = await _search(seeded, "rice")
    second = await _search(seeded, "rice")

    assert len(_ids(first)) == 20
    assert _ids(first) == _ids(second)
    # Equally close: by the shorter name, then by id.
    assert _ids(first) == [f"en:rice-{n:02}" for n in range(20)]


async def test_entries_that_are_equally_close_come_in_the_order_of_their_ids(
    seeded: RealDb,
) -> None:
    for concept_id in ("en:twin-b", "en:twin-a"):
        seeded.execute(
            "insert into public.off_concepts (id, name_en, folded, folded_slug, parents) "
            "values (%s, 'Twin', 'twin', 'twin', '{}')",
            (concept_id,),
        )

    assert _ids(await _search(seeded, "twin")) == ["en:twin-a", "en:twin-b"]
    # A text that folds to one character is searched by the name alone: the same order.
    for concept_id in ("en:bang-b", "en:bang-a"):
        seeded.execute(
            "insert into public.off_concepts (id, name_en, folded, folded_slug, parents) "
            "values (%s, 'Q!', 'q', 'q', '{}')",
            (concept_id,),
        )

    assert _ids(await _search(seeded, "q!")) == ["en:bang-a", "en:bang-b"]


async def test_a_text_that_folds_to_one_character_is_searched_by_name_the_closest_first(
    seeded: RealDb,
) -> None:
    # Made so that the order of their ids is the reverse of the order of their names'
    # closeness to "q": only the similarity puts the shortest name first.
    for concept_id, name, folded in (
        ("en:aaa-long", "Big Q! thing", "big q thing"),
        ("en:mmm-mid", "Q! mix", "q mix"),
        ("en:zzz-short", "Q!", "q"),
    ):
        seeded.execute(
            "insert into public.off_concepts (id, name_en, folded, folded_slug, parents) "
            "values (%s, %s, %s, %s, '{}')",
            (concept_id, name, folded, folded),
        )

    assert _ids(await _search(seeded, "q!")) == [
        "en:zzz-short",
        "en:mmm-mid",
        "en:aaa-long",
    ]


async def test_the_closer_name_comes_first(seeded: RealDb) -> None:
    _route_concepts(seeded)

    assert _ids(await _search(seeded, "oat"))[:2] == ["en:oat", "en:oat-flakes"]


async def test_the_search_is_for_signed_in_members_only(seeded: RealDb) -> None:
    _route_concepts(seeded)

    res = await call(seeded, LONER_ID, "GET", f"{CONCEPTS}?q=egg")
    assert res.status_code in (401, 403), res.text
    async with served(auth_app(seeded), seeded) as client:
        anonymous = await client.get(CONCEPTS, params={"q": "egg"})
    assert anonymous.status_code == 401, anonymous.text
    assert {"400", "422"} <= declared_statuses(seeded, "GET", CONCEPTS)
