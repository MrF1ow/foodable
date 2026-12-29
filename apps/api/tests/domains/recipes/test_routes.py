"""``/api/v1/recipes``: recipes, ingredients, a person's version and portions, cooking,
the plan and share links, for each kind of signed-in person; another household's
recipe is 404; a cook keeps the ledger whole and does not deadlock with an eat."""

import asyncio
import contextvars
import hashlib
import itertools
import json
import math
import time
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, LiteralString

import httpx
import psycopg
import pytest

from foodable_api.core import clock, permissions
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.db import Tx, run
from foodable_api.core.errors import CONCURRENT_CHANGE, ApiError, Code
from foodable_api.core.flags import CACHE
from foodable_api.domains.foods import service as foods_service
from foodable_api.domains.foods.repository import FoodsStore
from foodable_api.domains.kitchen import service as kitchen_service
from foodable_api.domains.nutrition import service as nutrition
from foodable_api.domains.recipes import repository as repo
from foodable_api.domains.recipes import service
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    LONER_ID,
    MEMBER_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    served,
)
from tests.domains.foods.conftest import set_strict_macros
from tests.domains.kitchen.conftest import (
    DAIRY,
    EGGS,
    FLOUR,
    FOREIGN_FOOD,
    FRIDGE,
    MILK,
    PRODUCE,
    SECOND_OTHER,
    SECOND_STORE,
    STORE,
    Twins,
    kitchen_rows,
    ledger_holds,
    race_pair,
    race_pairs,
    ts,
)
from tests.domains.recipes.conftest import OWNER, plan_day, today
from tests.support.bun_eval import bun_eval
from tests.support.ts_server import run_ts, user_actor

API = "/api/v1/recipes"


async def call(
    real: RealDb, user_id: str, method: str, path: str, body: Any = None
) -> Any:
    token = await create_session(user_id, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(
            method, path if path.startswith("/api/") else f"{API}{path}", json=body
        )


async def omelette(real: RealDb, person: str = OWNER_ID) -> dict[str, Any]:
    made = await call(
        real, person, "POST", "/recipes", {"name": "Omelette", "yield_portions": 2}
    )
    assert made.status_code == 201, made.text
    recipe = made.json()
    for food, amount, unit in ((EGGS, 4, "each"), (MILK, 100, "ml")):
        added = await call(
            real,
            person,
            "POST",
            f"/recipes/{recipe['id']}/ingredients",
            {"food_id": food, "amount": amount, "unit": unit},
        )
        assert added.status_code == 201, added.text
    return recipe


@pytest.mark.parametrize(
    "person", [OWNER_ID, ADMIN_ID, MEMBER_ID], ids=["owner", "admin", "member"]
)
async def test_every_member_makes_and_reads_a_recipe(
    kitchen: RealDb, person: str
) -> None:
    recipe = await omelette(kitchen, person)
    assert (recipe["creator_id"], recipe["verification"]) == (person, "verified")
    got = await call(kitchen, person, "GET", f"/recipes/{recipe['id']}")
    assert got.status_code == 200, got.text
    body = got.json()
    assert [(x["display_name"], x["quantity"]) for x in body["lines"]] == [
        ("Eggs", {"amount": 4, "unit": "each"}),
        ("Milk", {"amount": 100, "unit": "ml"}),
    ]
    assert [x["per_portion_amount"] for x in body["lines"]] == [2, 50]
    listed = await call(kitchen, person, "GET", "/recipes?q=omel")
    assert [r["name"] for r in listed.json()["recipes"]] == ["Omelette"]


async def test_another_households_owner_finds_nothing(kitchen: RealDb) -> None:
    recipe = await omelette(kitchen)
    rid = recipe["id"]
    for method, path, body in (
        ("GET", f"/recipes/{rid}", None),
        ("PATCH", f"/recipes/{rid}", {"name": "Mine now"}),
        ("DELETE", f"/recipes/{rid}", None),
        ("POST", f"/recipes/{rid}/cook", {"total_portions": 1}),
        ("PUT", f"/recipes/{rid}/portions/me", {"portion_count": 2}),
        ("POST", f"/recipes/{rid}/ingredients", {"food_id": EGGS, "amount": 1}),
    ):
        res = await call(kitchen, OTHER_OWNER_ID, method, path, body)
        assert res.status_code == 404, (method, path, res.text)
    listed = await call(kitchen, OTHER_OWNER_ID, "GET", "/recipes")
    assert listed.json() == {"recipes": []}
    assert kitchen.scalar("select name from public.recipes") == "Omelette"


async def test_only_the_creator_or_the_owner_deletes_a_recipe(kitchen: RealDb) -> None:
    recipe = await omelette(kitchen, MEMBER_ID)
    refused = await call(kitchen, ADMIN_ID, "DELETE", f"/recipes/{recipe['id']}")
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"] == (
        "Only the creator or household owner can delete this recipe."
    )
    done = await call(kitchen, OWNER_ID, "DELETE", f"/recipes/{recipe['id']}")
    assert done.status_code == 204
    assert kitchen.scalar("select count(*) from public.recipes") == 0


async def test_a_person_keeps_their_own_version_and_portions(kitchen: RealDb) -> None:
    recipe = await omelette(kitchen)
    rid = recipe["id"]
    eggs = (await call(kitchen, MEMBER_ID, "GET", f"/recipes/{rid}")).json()["lines"][0]
    changed = await call(
        kitchen,
        MEMBER_ID,
        "POST",
        f"/recipes/{rid}/variants/me/changes",
        {"action": "amount", "ingredient_id": eggs["id"], "amount": 6, "unit": "each"},
    )
    assert changed.status_code == 201, changed.text
    portion = await call(
        kitchen, MEMBER_ID, "PUT", f"/recipes/{rid}/portions/me", {"portion_count": 1.5}
    )
    assert portion.json()["portion_count"] == 1.5
    mine = (await call(kitchen, MEMBER_ID, "GET", f"/recipes/{rid}")).json()
    assert mine["has_version"] is True
    assert mine["portion_count"] == 1.5
    assert mine["lines"][0]["quantity"] == {"amount": 6, "unit": "each"}
    # The owner still reads the base recipe.
    base = (await call(kitchen, OWNER_ID, "GET", f"/recipes/{rid}")).json()
    assert base["has_version"] is False
    assert base["lines"][0]["quantity"] == {"amount": 4, "unit": "each"}
    cleared = await call(kitchen, MEMBER_ID, "DELETE", f"/recipes/{rid}/variants/me")
    assert cleared.json() == {"cleared": 1}


async def test_share_links_follow_the_flag(kitchen: RealDb) -> None:
    recipe = await omelette(kitchen)
    off = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/share-links",
        {"kind": "recipe", "recipe_id": recipe["id"]},
    )
    assert off.status_code == 404
    kitchen.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'mcp-share-links', 'true')",
        (HOUSEHOLD_ID,),
    )
    CACHE.invalidate()
    made = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/share-links",
        {"kind": "recipe", "recipe_id": recipe["id"]},
    )
    assert made.status_code == 201, made.text
    link = made.json()
    assert link["url"].startswith("http://api.test/s/")
    listed = await call(kitchen, MEMBER_ID, "GET", "/share-links")
    assert [x["id"] for x in listed.json()["links"]] == [link["link"]["id"]]
    other = await call(
        kitchen, OTHER_OWNER_ID, "DELETE", f"/share-links/{link['link']['id']}"
    )
    assert other.status_code == 404
    revoked = await call(
        kitchen, OWNER_ID, "DELETE", f"/share-links/{link['link']['id']}"
    )
    assert revoked.status_code == 204
    assert (await call(kitchen, OWNER_ID, "GET", "/share-links")).json() == {
        "links": []
    }


# ---- cooking through the ledger


async def _stock(real: RealDb, food_id: str, amount: float, unit: str) -> str:
    res = await call(
        real,
        OWNER_ID,
        "POST",
        "/api/v1/kitchen/fridge-items",
        {
            "location_id": FRIDGE,
            "kind": "food",
            "food_id": food_id,
            "amount": amount,
            "unit": unit,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


async def test_a_cook_takes_the_ingredients_through_the_ledger(kitchen: RealDb) -> None:
    recipe = await omelette(kitchen)
    await _stock(kitchen, EGGS, 6, "each")
    await _stock(kitchen, MILK, 1000, "ml")
    cooked = await call(
        kitchen,
        MEMBER_ID,
        "POST",
        f"/recipes/{recipe['id']}/cook",
        {"total_portions": 2},
    )
    assert cooked.status_code == 200, cooked.text
    assert cooked.json() == {
        "total_portions": 2,
        "shortfalls": [],
        "unmeasured": [],
        "already_cooked": False,
        "meal_ids": [],
    }
    left = kitchen.rows(
        "select food_id::text, amount::float8 from public.fridge_items order by 1"
    )
    assert left == [(EGGS, 2.0), (MILK, 900.0)]
    assert await ledger_holds() == []


async def test_a_cook_that_fails_after_the_stock_moves_logs_nothing(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ate it takes the stock and logs the meals in one transaction: when the
    meals cannot be written, the stock is put back too: stock and meals share one
    transaction, so a refused cook logs nothing."""
    recipe = await omelette(kitchen)
    await _stock(kitchen, EGGS, 6, "each")
    await _stock(kitchen, MILK, 1000, "ml")

    async def refuses(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("the log is down")

    monkeypatch.setattr(service, "write_recipe_meals", refuses)
    cooked = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"/recipes/{recipe['id']}/cook",
        {
            "total_portions": 2,
            "log_meals": True,
            "people": [{"member_id": OWNER_ID, "portions": 2}],
            "meal_type": "dinner",
            "submit_key": "k-fail",
        },
    )
    assert cooked.status_code == 500, cooked.text
    assert kitchen.scalar("select count(*) from public.meals") == 0
    assert kitchen.scalar("select count(*) from public.meal_items") == 0
    assert kitchen.rows(
        "select food_id::text, amount::float8 from public.fridge_items order by 1"
    ) == [(EGGS, 6.0), (MILK, 1000.0)]
    assert await ledger_holds() == []


_TS_COOK_SETUP = """
const R = await import(src + "/domain/recipes.ts");
const V = await import(src + "/domain/recipe-variants.ts");
const S = await import(src + "/domain/stock.ts");
const { liveRecipesStore, liveRecipeVariantsStore } = await import(src + "/db/recipes.ts");
const { liveFoodsStore } = await import(src + "/db/foods.ts");
const { liveFridgeStore } = await import(src + "/db/fridge.ts");
const { liveStockStore } = await import(src + "/db/stock.ts");
const recipes = liveRecipesStore();
const foods = liveFoodsStore();
const h = input.householdId;
const recipe = await R.createRecipe(recipes, {
    householdId: h, creatorId: input.userId, name: "Omelette", yieldPortions: 2,
    tags: [],
});
for (const [food, amount, unit] of input.lines) {
    await R.addRecipeIngredientById(recipes, foods, {
        householdId: h, recipeId: recipe.id, foodId: food, amount, unit,
    });
}
const eggs = (await recipes.listIngredients(h, recipe.id))
    .find((i) => i.foodId === input.eggs);
await V.setRecipeVariant(recipes, foods, liveRecipeVariantsStore(), {
    householdId: h, recipeId: recipe.id, userId: input.member,
    action: "amount", ingredientId: eggs.id, amount: 1, unit: "each",
});
for (const [food, amount, unit] of input.stock) {
    await S.addFridgeItemAdjust(liveFridgeStore(), liveStockStore(), foods, {
        householdId: h, foodId: food, amount, unit, locationId: input.fridge,
    });
}
return recipe.id;
"""

# TS's web cook sheet (``POST /recipes/:id/cook/confirm``), run whole: the session,
# the route's guards and the cook it starts, with the meal switch off.
_TS_WEB_COOK = """
process.env.SESSION_SECRET = input.secret;
process.env.OAUTH_CLIENT_ID = "foodable-test";
process.env.OAUTH_CLIENT_SECRET = input.secret;
const { app } = await import(src + "/index.ts");
// The web reads its viewer from the api since P15; the test fake answers it with
// the person's membership as the TS code reads it.
const { installFakeApi, testSessionCookie } = await import(
    src + "/test-support/fake-api.ts"
);
installFakeApi();
const out = [];
for (const s of input.cooks) {
    const form = new URLSearchParams({ servings: String(s.servings), meal_type: "dinner" });
    if (s.version) form.set("version", s.version);
    if (s.key !== null) form.set("submit_key", s.key);
    const res = await app.request(`http://x/recipes/${input.recipeId}/cook/confirm`, {
        method: "POST",
        headers: {
            cookie: testSessionCookie(input.userId),
            "content-type": "application/x-www-form-urlencoded",
        },
        body: form.toString(),
    });
    out.push([res.status, res.status === 303 ? "" : await res.text()]);
}
return out;
"""

_COOKS: list[dict[str, Any]] = [
    # The member's version (1 egg for the recipe's 2 portions), under one key.
    {"servings": 2, "version": MEMBER_ID, "key": "sheet-1"},
    # The same sheet again: nothing more is taken.
    {"servings": 2, "version": MEMBER_ID, "key": "sheet-1"},
    {"servings": 1000, "version": None, "key": "sheet-big"},
    {"servings": 0, "version": None, "key": "sheet-none"},
    # Someone outside the household names no version: the base is cooked.
    {"servings": 1, "version": OTHER_OWNER_ID, "key": " sheet 2!"},
    # The same key once TS's form cleaning has run.
    {"servings": 1, "version": None, "key": "sheet2"},
    {"servings": 0.5, "version": None, "key": "k" * 70},
    {"servings": 0.5, "version": None, "key": "k" * 64 + "zz"},
    # No key: each submit cooks.
    {"servings": 0.5, "version": None, "key": None},
    {"servings": 0.5, "version": None, "key": ""},
]


_TS_COOK_IDS = """
const { cookMovementId } = await import(server + "/src/domain/stock.ts");
return input.map(([h, r, key, n]) => cookMovementId(h, r, key, n));
"""


def _keyed_ids(url: str) -> list[str]:
    """The ids of the ledger rows the cooks wrote, those a submit key names."""
    with psycopg.connect(url, autocommit=True) as conn:
        return sorted(
            row[0]
            for row in conn.execute(
                "select id::text from public.stock_movements "
                "where household_id = %s and reason = 'cook' "
                "and substr(id::text, 15, 1) = '5'",
                (HOUSEHOLD_ID,),
            ).fetchall()
        )


def _ts_cook_ids(recipe_id: str) -> list[str]:
    """TS's ``cookMovementId`` for the keyed cooks below, 2 rows each (eggs, milk)."""
    keys = ["sheet-1", "sheet2", "k" * 64]
    return sorted(
        bun_eval(
            _TS_COOK_IDS,
            [[HOUSEHOLD_ID, recipe_id, k, n] for k in keys for n in (0, 1)],
        )
    )


async def test_a_rest_cook_takes_what_typescripts_web_cook_sheet_takes(
    twins: Twins, tmp_path: Path
) -> None:
    """The submit key (a repeat takes nothing), the person's version and the
    999-servings cap, as TS's web cook sheet has them: the same refusals, and the
    same fridge, ledger and ledger row ids on twin databases."""
    owner = user_actor(OWNER_ID, HOUSEHOLD_ID)
    setup: dict[str, Any] = {
        "householdId": HOUSEHOLD_ID,
        "userId": OWNER_ID,
        "member": MEMBER_ID,
        "eggs": EGGS,
        "fridge": FRIDGE,
        "lines": [[EGGS, 4, "each"], [MILK, 100, "ml"]],
        "stock": [[EGGS, 30, "each"], [MILK, 3000, "ml"]],
    }
    ts_recipe = run_ts(
        twins.ts_owner_url,
        twins.ts_app_url,
        tmp_path,
        _TS_COOK_SETUP,
        actor=owner,
        **setup,
    )
    api_recipe = run_ts(
        twins.mixed.owner_url,
        twins.mixed.app_url,
        tmp_path,
        _TS_COOK_SETUP,
        actor=owner,
        **setup,
    )
    assert kitchen_rows(twins.mixed.owner_url) == kitchen_rows(twins.ts_owner_url)
    ts_out = run_ts(
        twins.ts_owner_url,
        twins.ts_app_url,
        tmp_path,
        _TS_WEB_COOK,
        actor=owner,
        secret="s" * 32,
        userId=OWNER_ID,
        recipeId=ts_recipe,
        cooks=_COOKS,
    )
    api_out: list[Any] = []
    for cook in _COOKS:
        res = await call(
            twins.mixed,
            OWNER_ID,
            "POST",
            f"/recipes/{api_recipe}/cook",
            {
                "total_portions": cook["servings"],
                "version": cook["version"],
                "submit_key": cook["key"],
            },
        )
        api_out.append(res)
    for (status, page), res, cook in zip(ts_out, api_out, _COOKS, strict=True):
        if status == 303:
            assert res.status_code == 200, (cook, res.text)
        else:
            assert (status, res.status_code) == (400, 422), (cook, res.text)
            assert res.json()["detail"] in page, cook
    assert [r.status_code == 200 and r.json()["already_cooked"] for r in api_out] == [
        False, True, False, False, False, True, False, True, False, False,
    ]  # fmt: skip
    api_rows = kitchen_rows(twins.mixed.owner_url)
    assert api_rows == kitchen_rows(twins.ts_owner_url)
    # The member's version (1 egg for 2 portions) once, then 1 + 0.5 + 0.5 + 0.5
    # portions of the base's 2 eggs a portion.
    assert [r[4] for r in api_rows["items"] if r[0] == EGGS] == [30 - 1 - 5]
    # Each server names a keyed cook's ledger rows as TS's cookMovementId does.
    assert _keyed_ids(twins.ts_owner_url) == _ts_cook_ids(ts_recipe)
    assert _keyed_ids(twins.mixed.owner_url) == _ts_cook_ids(api_recipe)


async def test_two_submits_of_one_cook_sheet_in_flight_take_the_ingredients_once(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    await _stock(kitchen, EGGS, 6, "each")
    await _stock(kitchen, MILK, 1000, "ml")

    async def cook() -> bool:
        done = await service.cook_recipe(
            OWNER,
            HOUSEHOLD_ID,
            recipe["id"],
            2,
            actor_user_id=OWNER_ID,
            submit_key="sheet-1",
        )
        return done.already_cooked

    assert sorted(await asyncio.gather(*(cook() for _ in range(4)))) == [
        False,
        True,
        True,
        True,
    ]
    left = kitchen.rows(
        "select food_id::text, amount::float8 from public.fridge_items order by 1"
    )
    assert left == [(EGGS, 2.0), (MILK, 900.0)]
    assert await ledger_holds() == []


async def test_two_cooks_that_draw_in_opposite_orders_do_not_deadlock(
    kitchen: RealDb,
) -> None:
    """One recipe lists eggs then milk, the other milk then eggs: drawn in recipe
    order, the two would each hold one item and wait for the other. A cook locks
    every item it may draw from first, in the kitchen's one order, so they queue."""
    omelette_ = await omelette(kitchen)
    batter = (
        await call(
            kitchen,
            OWNER_ID,
            "POST",
            "/recipes",
            {"name": "Batter", "yield_portions": 1},
        )
    ).json()
    for food, amount, unit in ((MILK, 100, "ml"), (EGGS, 1, "each")):
        added = await call(
            kitchen,
            OWNER_ID,
            "POST",
            f"/recipes/{batter['id']}/ingredients",
            {"food_id": food, "amount": amount, "unit": unit},
        )
        assert added.status_code == 201, added.text
    eggs = await _stock(kitchen, EGGS, 60, "each")
    await _stock(kitchen, MILK, 5000, "ml")

    async def cook(recipe_id: str) -> None:
        await service.cook_recipe(
            OWNER, HOUSEHOLD_ID, recipe_id, 1, actor_user_id=OWNER_ID
        )

    async def eat() -> None:
        await kitchen_service.eat(OWNER, HOUSEHOLD_ID, OWNER_ID, eggs, 1, "snack")

    rounds = 6
    await asyncio.wait_for(
        asyncio.gather(
            *(
                job
                for _ in range(rounds)
                for job in (cook(omelette_["id"]), cook(batter["id"]), eat())
            )
        ),
        timeout=120,
    )
    # Each round: the omelette's 2 eggs (a portion of 2), the batter's 1, one eaten.
    assert (
        kitchen.scalar(
            "select sum(amount)::float8 from public.fridge_items where food_id = %s",
            (EGGS,),
        )
        == 60 - rounds * 4
    )
    assert await ledger_holds() == []


# ---- versions against the base, imports, drafts and the grocery list


async def anonymous(real: RealDb, method: str, path: str, body: Any = None) -> Any:
    async with served(auth_app(real), real) as client:
        return await client.request(method, f"{API}{path}", json=body)


async def _member_version(real: RealDb, rid: str, amount: float) -> None:
    eggs = (await call(real, MEMBER_ID, "GET", f"/recipes/{rid}")).json()["lines"][0]
    changed = await call(
        real,
        MEMBER_ID,
        "POST",
        f"/recipes/{rid}/variants/me/changes",
        {
            "action": "amount",
            "ingredient_id": eggs["id"],
            "amount": amount,
            "unit": "each",
        },
    )
    assert changed.status_code == 201, changed.text


async def test_a_manager_compares_aligns_and_resets_versions(kitchen: RealDb) -> None:
    rid = (await omelette(kitchen))["id"]
    await _member_version(kitchen, rid, 6)
    path = f"/recipes/{rid}/versions"
    # Only the owner and admins align: a member is refused, someone without a
    # household is told so, a visitor is not signed in, another household finds
    # nothing.
    assert (await call(kitchen, MEMBER_ID, "GET", path)).status_code == 403
    loner = await call(kitchen, LONER_ID, "GET", path)
    assert (loner.status_code, loner.json()["code"]) == (403, "no_household")
    assert (await anonymous(kitchen, "GET", path)).status_code == 401
    assert (await call(kitchen, OTHER_OWNER_ID, "GET", path)).status_code == 404
    compare = await call(kitchen, ADMIN_ID, "GET", path)
    assert compare.status_code == 200, compare.text
    body = compare.json()
    [theirs] = body["versions"]
    assert theirs["user_id"] == MEMBER_ID
    [diff] = theirs["differences"]
    assert (diff["kind"], diff["base"], diff["version"]) == (
        "amount",
        {"amount": 4, "unit": "each"},
        {"amount": 6, "unit": "each"},
    )
    assert {m["user_id"] for m in body["using_base"]} == {OWNER_ID, ADMIN_ID}
    change = {"user_id": MEMBER_ID, "ref": diff["ref"], "row_key": "stale"}
    stale = await call(kitchen, OWNER_ID, "POST", f"{path}/align", change)
    assert (stale.status_code, stale.json()["detail"]) == (
        422,
        "Their change changed; look again.",
    )
    change["row_key"] = diff["row_key"]
    refused = await call(kitchen, MEMBER_ID, "POST", f"{path}/align", change)
    assert refused.status_code == 403
    aligned = await call(kitchen, OWNER_ID, "POST", f"{path}/align", change)
    assert aligned.status_code == 200, aligned.text
    assert aligned.json() | {"ingredient_id": None} == {
        "kind": "amount",
        "ingredient_id": None,
        "removed": 1,
        "converted": 0,
        "kept": [],
    }
    lines = (await call(kitchen, OWNER_ID, "GET", f"/recipes/{rid}")).json()["lines"]
    assert lines[0]["quantity"] == {"amount": 6, "unit": "each"}
    # A reset takes back exactly the rows its preview showed.
    await _member_version(kitchen, rid, 2)
    reset = f"{path}/{MEMBER_ID}/reset"
    assert (await call(kitchen, MEMBER_ID, "GET", reset)).status_code == 403
    preview = await call(kitchen, ADMIN_ID, "GET", reset)
    assert preview.status_code == 200, preview.text
    keys = preview.json()["row_keys"]
    assert preview.json()["override_count"] == len(keys) == 1
    wrong = await call(kitchen, ADMIN_ID, "POST", reset, {"row_keys": ["x@y"]})
    assert wrong.status_code == 422
    done = await call(kitchen, ADMIN_ID, "POST", reset, {"row_keys": keys})
    assert (done.status_code, done.json()) == (200, {"reset": 1})
    none_left = await call(kitchen, ADMIN_ID, "GET", reset)
    assert none_left.json()["detail"] == "That person has no version of this recipe."


async def test_a_member_imports_text_and_discards_the_draft(kitchen: RealDb) -> None:
    text = {"text": "Shakshuka\n4 eggs\n200 ml milk\n1. Simmer", "credit": "Amy"}
    assert (await anonymous(kitchen, "POST", "/imports/text", text)).status_code == 401
    loner = await call(kitchen, LONER_ID, "POST", "/imports/text", text)
    assert loner.status_code == 403
    made = await call(kitchen, MEMBER_ID, "POST", "/imports/text", text)
    assert made.status_code == 200, made.text
    outcome = made.json()
    assert (outcome["status"], outcome["recipe_name"]) == ("imported", "Shakshuka")
    assert outcome["message"].startswith("Imported Shakshuka")
    rid = outcome["recipe_id"]
    nothing = await call(kitchen, MEMBER_ID, "POST", "/imports/text", {"text": "  "})
    assert nothing.json()["status"] == "no_recipe_in_text"
    bad = await call(kitchen, MEMBER_ID, "POST", "/imports/url", {"url": "not a link"})
    assert bad.status_code == 200, bad.text
    assert bad.json()["status"] == "invalid_link"
    # A draft is not on the list yet, and only its creator or the owner throws it
    # away; a saved recipe is not a draft.
    eggs = f"/recipes/{rid}/foods/{EGGS}/grocery"
    assert (await call(kitchen, MEMBER_ID, "POST", eggs)).status_code == 409
    other = await call(kitchen, ADMIN_ID, "DELETE", f"/recipes/{rid}/draft")
    assert other.status_code == 403, other.text
    gone = await call(kitchen, OTHER_OWNER_ID, "DELETE", f"/recipes/{rid}/draft")
    assert gone.status_code == 404
    done = await call(kitchen, MEMBER_ID, "DELETE", f"/recipes/{rid}/draft")
    assert done.status_code == 204, done.text
    assert kitchen.scalar("select count(*) from public.recipes") == 0
    saved = (await omelette(kitchen))["id"]
    kept = await call(kitchen, OWNER_ID, "DELETE", f"/recipes/{saved}/draft")
    assert (kept.status_code, kept.json()["detail"]) == (
        409,
        "Omelette was already saved, so it was not discarded.",
    )


async def test_a_shared_recipe_import_follows_the_flag(kitchen: RealDb) -> None:
    both = {"url": "https://x.example/s/abc", "document": "{}"}
    off = await call(kitchen, MEMBER_ID, "POST", "/imports/shared", both)
    assert off.status_code == 404
    kitchen.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'mcp-share-links', 'true')",
        (HOUSEHOLD_ID,),
    )
    CACHE.invalidate()
    refused = await call(kitchen, MEMBER_ID, "POST", "/imports/shared", both)
    assert (refused.status_code, refused.json()["detail"]) == (
        422,
        "Give either a url or a document, not both.",
    )
    junk = await call(kitchen, MEMBER_ID, "POST", "/imports/shared", {"document": "{"})
    assert junk.status_code == 422, junk.text


async def test_a_recipe_s_foods_go_on_the_grocery_list(kitchen: RealDb) -> None:
    rid = (await omelette(kitchen))["id"]
    eggs = f"/recipes/{rid}/foods/{EGGS}/grocery"
    first = await call(kitchen, MEMBER_ID, "POST", eggs)
    assert first.status_code == 200, first.text
    again = await call(kitchen, MEMBER_ID, "POST", eggs)
    assert again.json() == first.json() | {"already_on_list": True}
    assert first.json()["already_on_list"] is False
    flour = f"/recipes/{rid}/foods/{FLOUR}/grocery"
    assert (await call(kitchen, MEMBER_ID, "POST", flour)).status_code == 404
    assert (await call(kitchen, OTHER_OWNER_ID, "POST", eggs)).status_code == 404
    whole = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"/recipes/{rid}/grocery",
        {"store_id": STORE, "total_portions": 4},
    )
    assert whole.status_code == 200, whole.text
    body = whole.json()
    assert body["total_portions"] == 4
    # Eggs were already on the list; the milk comes on for four portions.
    assert [(r["display_name"], r["remainder"]) for r in body["lines"]] == [
        ("Eggs", {"amount": 8, "unit": "each"}),
        ("Milk", {"amount": 200, "unit": "ml"}),
    ]
    stranger = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"/recipes/{rid}/grocery",
        {"store_id": STORE, "member_ids": [OTHER_OWNER_ID]},
    )
    assert stranger.status_code == 422


# ---- the public share view

_TS_SHARE_VIEW = """
const { loadShareView } = await import(src + "/web/routes/share-links-load.ts");
const { resolveShareToken } = await import(src + "/domain/sharing.ts");
const { liveShareLinkStore } = await import(src + "/db/share-links.ts");
const { liveRecipesStore } = await import(src + "/db/recipes.ts");
const { liveGroceryStore } = await import(src + "/db/grocery.ts");
const { liveSettingsStore } = await import(src + "/db/settings.ts");
const out = [];
for (const token of input.tokens) {
    const link = await resolveShareToken(liveShareLinkStore(), token, new Date());
    out.push(link && await loadShareView(link, {
        recipes: liveRecipesStore(), grocery: liveGroceryStore(),
        settings: liveSettingsStore(),
    }));
}
return out;
"""


_TS_SHARE_DOCUMENT = """
const { loadShareDocument } = await import(src + "/web/routes/share-links-load.ts");
const { resolveShareToken } = await import(src + "/domain/sharing.ts");
const { liveShareLinkStore } = await import(src + "/db/share-links.ts");
const { liveRecipesStore } = await import(src + "/db/recipes.ts");
const { liveFoodsStore } = await import(src + "/db/foods.ts");
const out = [];
for (const token of input.tokens) {
    const link = await resolveShareToken(liveShareLinkStore(), token, new Date());
    out.push(link && await loadShareDocument(link, {
        recipes: liveRecipesStore(), foods: liveFoodsStore(),
    }));
}
return out;
"""


async def _share(real: RealDb, body: dict[str, Any]) -> str:
    made = await call(real, OWNER_ID, "POST", "/share-links", body)
    assert made.status_code == 201, made.text
    return made.json()["url"].rsplit("/", 1)[1]


def _fixed_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Share tokens made of fixed bytes, one set per token in turn: TypeScript's view
    of a token is recorded (``ts_recorded``), so the tokens it is asked about stay
    the same."""
    made = itertools.count()

    def secret_bytes(size: int) -> bytes:
        return hashlib.sha256(f"share#{next(made)}".encode()).digest()[:size]

    monkeypatch.setattr(service, "secret_bytes", secret_bytes)


async def test_a_visitor_reads_a_live_share_link_as_typescript_shows_it(
    kitchen: RealDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_secrets(monkeypatch)
    recipe = await omelette(kitchen)
    kitchen.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'mcp-share-links', 'true')",
        (HOUSEHOLD_ID,),
    )
    CACHE.invalidate()
    for food in (EGGS, MILK):
        added = await call(
            kitchen,
            OWNER_ID,
            "POST",
            f"/recipes/{recipe['id']}/foods/{food}/grocery",
        )
        assert added.status_code == 200, added.text
    tokens = [
        await _share(kitchen, {"kind": "recipe", "recipe_id": recipe["id"]}),
        await _share(kitchen, {"kind": "grocery_list"}),
    ]
    views: list[dict[str, Any]] = []
    for token in tokens:
        res = await anonymous(kitchen, "GET", f"/share-views/{token}")
        assert res.status_code == 200, res.text
        assert res.headers["cache-control"] == "no-store"
        assert res.headers["referrer-policy"] == "no-referrer"
        views.append({k: v for k, v in res.json().items() if v is not None})
    assert views == ts(kitchen, tmp_path, _TS_SHARE_VIEW, tokens=tokens)
    assert views[0]["recipe"]["ingredients"][0] == {
        "name": "Eggs",
        "amount": 4,
        "unit": "each",
        "note": None,
    }
    assert [s["name"] for s in views[1]["list"]["stores"]] == ["Corner shop"]
    # Every refusal is the same 404: a junk token, the flag off, a revoked link.
    junk = await anonymous(kitchen, "GET", "/share-views/not-a-token")
    assert (junk.status_code, junk.headers["cache-control"]) == (404, "no-store")
    kitchen.execute("delete from public.feature_flag_values")
    CACHE.invalidate()
    off = await anonymous(kitchen, "GET", f"/share-views/{tokens[0]}")
    assert (off.status_code, off.json()) == (404, junk.json())


async def test_a_live_recipe_link_serves_typescripts_portable_document(
    kitchen: RealDb, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_secrets(monkeypatch)
    recipe = await omelette(kitchen)
    kitchen.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'mcp-share-links', 'true')",
        (HOUSEHOLD_ID,),
    )
    CACHE.invalidate()
    # Pasted text's stray control characters are dropped, a per-100 ml food says
    # so, and a step and a tag keep their newline and tab.
    kitchen.execute(
        "update public.recipes set name = %s, instructions = %s, tags = %s "
        "where id = %s",
        ("Omelette\x0b for two", "Whisk.\x0cFry.\nServe\t hot.", ["quick", "\x07"],
            recipe["id"]),
    )  # fmt: skip
    kitchen.execute(
        "update public.foods set nutrition_basis = '100ml', calories = 64.5 "
        "where id = %s",
        (MILK,),
    )
    # An ingredient whose food is another household's ships as an unknown food.
    flour = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"/recipes/{recipe['id']}/ingredients",
        {"food_id": FLOUR, "amount": 50, "unit": "g"},
    )
    assert flour.status_code == 201, flour.text
    kitchen.execute(
        "update public.recipe_ingredients set food_id = %s where food_id = %s",
        (FOREIGN_FOOD, FLOUR),
    )
    other = await call(kitchen, OTHER_OWNER_ID, "POST", "/recipes", {"name": "Theirs"})
    assert other.status_code == 201, other.text
    live = await _share(kitchen, {"kind": "recipe", "recipe_id": recipe["id"]})
    grocery = await _share(kitchen, {"kind": "grocery_list"})
    revoked = await _share(kitchen, {"kind": "recipe", "recipe_id": recipe["id"]})
    expired = await _share(kitchen, {"kind": "recipe", "recipe_id": recipe["id"]})
    theirs = await _share(kitchen, {"kind": "recipe", "recipe_id": recipe["id"]})
    hashed = {t: service.hash_share_token(t) for t in (revoked, expired, theirs)}
    kitchen.execute(
        "update public.share_links set revoked_at = now() where token_hash = %s",
        (hashed[revoked],),
    )
    kitchen.execute(
        "update public.share_links set expires_at = now() - interval '1 minute' "
        "where token_hash = %s",
        (hashed[expired],),
    )
    # A link whose target names another household's recipe reads nothing.
    kitchen.execute(
        "update public.share_links set target_id = %s where token_hash = %s",
        (other.json()["id"], hashed[theirs]),
    )
    tokens = [live, grocery, revoked, expired, theirs, "not-a-token"]
    expected = ts(kitchen, tmp_path, _TS_SHARE_DOCUMENT, tokens=tokens)
    assert expected[0] is not None
    assert expected[1:] == [None] * 5
    answers = [
        await anonymous(kitchen, "GET", f"/share-views/{token}/document")
        for token in tokens
    ]
    for res in answers:
        assert res.headers["cache-control"] == "no-store"
        assert res.headers["referrer-policy"] == "no-referrer"
        assert res.headers["x-robots-tag"] == "noindex"
    assert answers[0].status_code == 200, answers[0].text
    assert answers[0].json() == expected[0]
    assert answers[0].json()["name"] == "Omelette for two"
    assert answers[0].json()["ingredients"][1]["food"]["nutrition_basis"] == "100ml"
    assert "nutrition_basis" not in answers[0].json()["ingredients"][0]["food"]
    assert set(answers[0].json()["ingredients"][2]["food"].values()) == {None}
    refusals = [(res.status_code, res.json()) for res in answers[1:]]
    assert refusals == [refusals[0]] * 5
    assert refusals[0][0] == 404
    # The share view answers the same 404, and the flag off is that 404 too.
    view = await anonymous(kitchen, "GET", "/share-views/not-a-token")
    assert (view.status_code, view.json()) == refusals[0]
    kitchen.execute("delete from public.feature_flag_values")
    CACHE.invalidate()
    off = await anonymous(kitchen, "GET", f"/share-views/{live}/document")
    assert (off.status_code, off.json()) == refusals[0]
    # The view and the document spend one per-IP budget, as /s/* does.
    async with served(auth_app(kitchen), kitchen) as client:
        statuses = [
            (await client.get(f"{API}/share-views/{live}{suffix}")).status_code
            for suffix in ("/document", "") * 35
        ]
        spent = await client.get(f"{API}/share-views/{live}/document")
    assert 429 in statuses
    assert set(statuses[statuses.index(429) :]) == {429}
    assert spent.status_code == 429
    assert spent.headers["retry-after"]
    assert spent.headers["cache-control"] == "no-store"


# ---- the routes the household app's pages and forms read: the raw rows,
# the star, the unresolved-line and refusal writes, the cook sheet's logged
# serving, Saved's bulk delete with recipes, and the recipe pages' views.

NO_ROW = "00000000-0000-0000-0000-000000000000"


def share_links_on(real: RealDb) -> None:
    real.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'mcp-share-links', 'true')",
        (HOUSEHOLD_ID,),
    )
    CACHE.invalidate()


async def draft(real: RealDb, person: str = MEMBER_ID) -> str:
    made = await call(
        real,
        person,
        "POST",
        "/imports/text",
        {"text": "Shakshuka\n4 eggs\n200 ml milk\n1. Simmer"},
    )
    assert made.status_code == 200, made.text
    return str(made.json()["recipe_id"])


async def test_recipe_rows_are_the_households_recipes_or_one(kitchen: RealDb) -> None:
    rid = (await omelette(kitchen))["id"]
    rows = (await call(kitchen, MEMBER_ID, "GET", "/recipe-rows")).json()
    assert [r["name"] for r in rows["recipes"]] == ["Omelette"]
    assert [i["display_name"] for i in rows["ingredients"]] == ["Eggs", "Milk"]
    assert rows["favourite_ids"] == []
    bare = (
        await call(kitchen, MEMBER_ID, "GET", "/recipe-rows?ingredients=false")
    ).json()
    assert (len(bare["recipes"]), bare["ingredients"]) == (1, [])
    one = (
        await call(kitchen, MEMBER_ID, "GET", f"/recipe-rows?recipe_id={rid}")
    ).json()
    assert [r["id"] for r in one["recipes"]] == [rid]
    assert one["imports"] == []
    foreign = await call(
        kitchen, OTHER_OWNER_ID, "GET", f"/recipe-rows?recipe_id={rid}"
    )
    assert foreign.json()["recipes"] == []
    assert (await call(kitchen, LONER_ID, "GET", "/recipe-rows")).status_code == 403


async def test_rest_says_which_kind_an_unresolved_line_is_and_tools_do_not(
    kitchen: RealDb,
) -> None:
    """A line the server read and found no food for carries ``reason: "not_found"``
    in the REST answers (the import's, and the import row's); a line it could not
    read carries none. The words say it either way."""
    # With ``strict-macros`` on, and the household's foods whole, so the eggs line is
    # not held for numbers and the problems are the two lines that were not placed.
    kitchen.execute(
        "update public.foods set calories = 100, protein_g = 1, carbs_g = 1, "
        "fat_g = 1, nutrition_source = 'manual'"
    )
    set_strict_macros(kitchen, True)
    text = (
        "Quinoa bowl\nIngredients\n4 eggs\n100 g quinoa\n200g flour 100g sugar\n1. Stir"
    )
    made = await call(kitchen, MEMBER_ID, "POST", "/imports/text", {"text": text})
    assert made.status_code == 200, made.text
    outcome = made.json()
    found = '"100 g quinoa" was not found. Pick a food for it, or add one.'
    unreadable = '"200g flour 100g sugar" couldn\'t be read as an ingredient.'
    assert [
        (p["line"], p["message"], p.get("reason")) for p in outcome["problems"]
    ] == [
        ("100 g quinoa", found, "not_found"),
        ("200g flour 100g sugar", unreadable, None),
    ]
    rows = (
        await call(
            kitchen, MEMBER_ID, "GET", f"/recipe-rows?recipe_id={outcome['recipe_id']}"
        )
    ).json()
    [row] = rows["imports"]
    assert [(p["line"], p["message"], p.get("reason")) for p in row["problems"]] == [
        ("100 g quinoa", found, "not_found"),
        ("200g flour 100g sugar", unreadable, None),
    ]
    assert row["unresolved_lines"] == ["100 g quinoa", "200g flour 100g sugar"]


async def test_rest_answers_what_a_line_not_found_was_read_as_and_nothing_for_one_not_read(
    kitchen: RealDb,
) -> None:
    """A line no food stands on carries its ``name`` and the ``amount``, ``unit`` and
    ``note`` it had, in the import's answer and the import row's alike; a line the
    server could not read carries none of them."""
    set_strict_macros(kitchen, True)
    text = (
        "Quinoa bowl\nIngredients\n4 eggs\n100 g quinoa, rinsed\n"
        "200g flour 100g sugar\n1. Stir"
    )
    made = await call(kitchen, MEMBER_ID, "POST", "/imports/text", {"text": text})
    assert made.status_code == 200, made.text
    outcome = made.json()
    rows = (
        await call(
            kitchen, MEMBER_ID, "GET", f"/recipe-rows?recipe_id={outcome['recipe_id']}"
        )
    ).json()
    [row] = rows["imports"]
    read = {"name": "quinoa", "amount": 100, "unit": "g", "note": "rinsed"}
    for problems in (outcome["problems"], row["problems"]):
        by_line = {p["line"]: p for p in problems}
        found = by_line["100 g quinoa, rinsed"]
        assert {k: found.get(k) for k in read} == read
        unread = by_line["200g flour 100g sugar"]
        assert {k: unread.get(k) for k in read} == dict.fromkeys(read)


async def test_the_star_is_set_either_way_and_never_on_a_draft(kitchen: RealDb) -> None:
    rid = (await omelette(kitchen))["id"]
    star = f"/recipes/{rid}/favourites/me"
    for on in (True, True):
        done = await call(kitchen, MEMBER_ID, "PUT", star, {"on": on})
        assert done.status_code == 204, done.text
    rows = (await call(kitchen, MEMBER_ID, "GET", "/recipe-rows")).json()
    assert rows["favourite_ids"] == [rid]
    assert (await call(kitchen, OWNER_ID, "GET", "/recipe-rows")).json()[
        "favourite_ids"
    ] == []
    await call(kitchen, MEMBER_ID, "PUT", star, {"on": False})
    rows = (await call(kitchen, MEMBER_ID, "GET", "/recipe-rows")).json()
    assert rows["favourite_ids"] == []
    did = await draft(kitchen)
    refused = await call(
        kitchen, MEMBER_ID, "PUT", f"/recipes/{did}/favourites/me", {"on": True}
    )
    assert (refused.status_code, refused.json()["detail"]) == (
        409,
        "That recipe is a draft; save it first.",
    )
    foreign = await call(kitchen, OTHER_OWNER_ID, "PUT", star, {"on": True})
    assert foreign.status_code == 404


async def test_an_unresolved_line_is_resolved_or_dropped(kitchen: RealDb) -> None:
    did = await draft(kitchen)
    kitchen.execute(
        "update public.recipe_imports set unresolved_lines = "
        """'["a pinch of salt", "chives to finish"]'::jsonb where recipe_id = %s""",
        (did,),
    )
    path = f"/recipes/{did}/unresolved-lines"
    nameless = await call(
        kitchen, MEMBER_ID, "POST", f"{path}/resolve", {"line": "a pinch of salt"}
    )
    assert (nameless.status_code, nameless.json()["detail"]) == (
        422,
        "Enter a food name.",
    )
    added = await call(
        kitchen,
        MEMBER_ID,
        "POST",
        f"{path}/resolve",
        {"line": "a pinch of salt", "food_id": EGGS, "amount": 1, "unit": "each"},
    )
    assert added.status_code == 201, added.text
    again = await call(
        kitchen,
        MEMBER_ID,
        "POST",
        f"{path}/resolve",
        {"line": "a pinch of salt", "food_id": EGGS, "amount": 1, "unit": "each"},
    )
    assert (again.status_code, again.json()["detail"]) == (
        422,
        "That line is already handled.",
    )
    dropped = await call(
        kitchen, MEMBER_ID, "POST", f"{path}/drop", {"line": "chives to finish"}
    )
    assert dropped.status_code == 204, dropped.text
    left = kitchen.scalar(
        "select unresolved_lines::text from public.recipe_imports where recipe_id = %s",
        (did,),
    )
    assert left == "[]"


@pytest.mark.parametrize("strict", [True, False])
async def test_resolving_or_dropping_a_line_clears_one_of_two_equal_lines(
    kitchen: RealDb, strict: bool
) -> None:
    did = await draft(kitchen)
    kitchen.execute(
        "update public.recipe_imports set unresolved_lines = "
        """'["chives", "chives", "salt", "salt"]'::jsonb where recipe_id = %s""",
        (did,),
    )
    set_strict_macros(kitchen, strict)
    kitchen.execute(
        "update public.foods set calories = 100, protein_g = 1, carbs_g = 1, "
        "fat_g = 1, nutrition_source = 'manual'"
    )
    path = f"/recipes/{did}/unresolved-lines"

    def left() -> str:
        return str(
            kitchen.scalar(
                "select unresolved_lines::text from public.recipe_imports "
                "where recipe_id = %s",
                (did,),
            )
        )

    resolved = await call(
        kitchen,
        MEMBER_ID,
        "POST",
        f"{path}/resolve",
        {"line": "chives", "food_id": EGGS, "amount": 1, "unit": "each"},
    )
    assert resolved.status_code == 201, resolved.text
    assert json.loads(left()) == ["chives", "salt", "salt"]
    dropped = await call(kitchen, MEMBER_ID, "POST", f"{path}/drop", {"line": "salt"})
    assert dropped.status_code == 204, dropped.text
    assert json.loads(left()) == ["chives", "salt"]
    for line in ("chives", "salt", "salt"):
        done = await call(kitchen, MEMBER_ID, "POST", f"{path}/drop", {"line": line})
        assert done.status_code == 204, done.text
    assert json.loads(left()) == []


async def test_blocked_links_are_cleared_by_a_manager(kitchen: RealDb) -> None:
    for host, days in (("example.com", 1), ("old.example", -1), ("x.example", 2)):
        kitchen.execute(
            "insert into public.fetch_host_refusals "
            "(household_id, host, status, expires_at) "
            "values (%s, %s, 403, now() + make_interval(days => %s))",
            (HOUSEHOLD_ID, host, days),
        )
    listed = await call(kitchen, MEMBER_ID, "GET", "/fetch-refusals")
    assert listed.json() == {"hosts": ["x.example", "example.com"]}
    member = await call(kitchen, MEMBER_ID, "DELETE", "/fetch-refusals")
    assert member.status_code == 403
    blank = await call(kitchen, ADMIN_ID, "DELETE", "/fetch-refusals?host=.")
    assert blank.status_code == 422, blank.text
    assert blank.json()["detail"] == "Enter a valid host."
    one = await call(kitchen, ADMIN_ID, "DELETE", "/fetch-refusals?host=X.example")
    assert one.json() == {"cleared": 1}
    rest = await call(kitchen, OWNER_ID, "DELETE", "/fetch-refusals")
    assert rest.json() == {"cleared": 1}
    # An expired refusal is not in force, so it is left for the sweep.
    assert kitchen.scalar(
        "select string_agg(host, ',') from public.fetch_host_refusals"
    ) == ("old.example")


async def test_ate_it_logs_the_people_once_per_submit(kitchen: RealDb) -> None:
    rid = (await omelette(kitchen))["id"]
    body: dict[str, Any] = {
        "total_portions": 2,
        "log_meals": True,
        "people": [{"member_id": OWNER_ID, "portions": 1}],
        "meal_type": "breakfast",
        "submit_key": "k-1",
    }
    first = await call(kitchen, OWNER_ID, "POST", f"/recipes/{rid}/cook", body)
    assert first.status_code == 200, first.text
    assert first.json()["already_cooked"] is False
    assert len(first.json()["meal_ids"]) == 1
    again = await call(kitchen, OWNER_ID, "POST", f"/recipes/{rid}/cook", body)
    assert again.json()["already_cooked"] is True
    assert again.json()["meal_ids"] == []
    meals = kitchen.rows(
        "select meal_type, description, idempotency_key from public.meals "
        "where user_id = %s",
        (OWNER_ID,),
    )
    assert meals == [("breakfast", "1 portion Omelette", f"k-1:{OWNER_ID}:{today()}")]
    assert await ledger_holds() == []


async def test_saved_bulk_delete_takes_recipes_in_the_same_batch(
    kitchen: RealDb,
) -> None:
    mine = (await omelette(kitchen, MEMBER_ID))["id"]
    owners = (
        await call(kitchen, OWNER_ID, "POST", "/recipes", {"name": "Toast"})
    ).json()["id"]
    path = "/api/v1/foods/saved-archives"
    forbidden = await call(
        kitchen, MEMBER_ID, "POST", path, {"recipe_ids": [mine, owners]}
    )
    assert (forbidden.status_code, forbidden.json()["detail"]) == (
        422,
        "Only the creator or household owner can delete this recipe.",
    )
    stale = await call(kitchen, MEMBER_ID, "POST", path, {"recipe_ids": [mine, NO_ROW]})
    assert stale.status_code == 422
    assert stale.json()["detail"].startswith("Some of those are no longer there.")
    junk = await call(kitchen, MEMBER_ID, "POST", path, {"recipe_ids": ["nope"]})
    assert (junk.status_code, junk.json()["detail"]) == (
        422,
        "That selection is not valid.",
    )
    assert kitchen.scalar("select count(*) from public.recipes") == 2
    done = await call(
        kitchen,
        OWNER_ID,
        "POST",
        path,
        {"food_ids": [EGGS], "recipe_ids": [mine, owners]},
    )
    assert done.json() == {"status": "applied", "count": 3}
    assert kitchen.scalar("select count(*) from public.recipes") == 0
    assert kitchen.scalar(
        "select archived_at is not null from public.foods where id = %s", (EGGS,)
    )
    repeat = await call(
        kitchen, OWNER_ID, "POST", path, {"food_ids": [EGGS], "recipe_ids": [mine]}
    )
    # Nothing is left to do (the food is archived, the recipe gone): a repeat.
    assert repeat.json() == {"status": "already", "count": 0}


async def test_the_recipe_views_hold_each_pages_rows(kitchen: RealDb) -> None:
    rid = (await omelette(kitchen))["id"]
    listed = (
        await call(kitchen, MEMBER_ID, "GET", "/api/v1/views/recipe-pages/list")
    ).json()
    assert listed["viewer"]["user"]["id"] == MEMBER_ID
    page = listed["page"]
    assert [r["name"] for r in page["recipes"]["recipes"]] == ["Omelette"]
    assert EGGS in {f["id"] for f in page["foods"]["foods"]}
    one = (
        await call(
            kitchen, MEMBER_ID, "GET", f"/api/v1/views/recipe-pages/recipes/{rid}"
        )
    ).json()["page"]
    assert [r["id"] for r in one["recipes"]["recipes"]] == [rid]
    assert {m["user_id"] for m in one["members"]["members"]} >= {OWNER_ID, MEMBER_ID}
    gone = (
        await call(
            kitchen, MEMBER_ID, "GET", f"/api/v1/views/recipe-pages/recipes/{NO_ROW}"
        )
    ).json()["page"]
    assert gone["recipes"]["recipes"] == []
    alone = (
        await call(kitchen, LONER_ID, "GET", "/api/v1/views/recipe-pages/list")
    ).json()
    assert alone["page"] is None
    links = "/api/v1/views/settings/shared-links"
    off = (await call(kitchen, MEMBER_ID, "GET", links)).json()["page"]
    assert (off["links"], off["timezone"] != "") == (None, True)
    share_links_on(kitchen)
    on = (await call(kitchen, MEMBER_ID, "GET", links)).json()["page"]
    assert on["links"] == {"links": []}


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/plans"),
        ("PATCH", f"/plans/{NO_ROW}"),
        ("DELETE", f"/plans/{NO_ROW}"),
        ("POST", "/plans/missing/grocery"),
        ("GET", "/plan-rows"),
    ],
)
async def test_the_week_plan_routes_are_gone(
    kitchen: RealDb, method: str, path: str
) -> None:
    """Planning is pre-logging: no route reads or writes a plan any more."""
    gone = await call(kitchen, OWNER_ID, method, path, {})
    assert gone.status_code == 404, gone.text
    # The meals' own missing-foods read beside them is there.
    there = await call(
        kitchen, OWNER_ID, "GET", "/missing-foods?from=2026-01-01&to=2026-01-02"
    )
    assert there.status_code == 200, there.text


async def test_a_shared_import_refusal_says_why_in_the_web_s_words(
    kitchen: RealDb,
) -> None:
    share_links_on(kitchen)
    empty = await call(kitchen, MEMBER_ID, "POST", "/imports/shared", {"document": " "})
    assert (empty.status_code, empty.json()["detail"]) == (
        422,
        "Paste a share link or the recipe's JSON.",
    )
    assert empty.json()["reason"] == "not_share_link"
    nothing = await call(kitchen, MEMBER_ID, "POST", "/imports/shared", {})
    assert nothing.json()["detail"] == "Paste a share link or the recipe's JSON."
    plain = await call(
        kitchen, MEMBER_ID, "POST", "/imports/shared", {"url": "http://x.example/s/a"}
    )
    assert plain.json()["detail"] == (
        "Share links start with https://. Paste the whole link."
    )
    assert plain.json()["reason"] == "not_share_link"


# ---- a recipe write racing a merge or a Saved bulk delete
#
# One lock order: a recipe row before any food, and a food before the recipe's
# lines and versions. A merge locks its foods and then the lines it repoints; a
# recipe write holds the recipe, then key-share locks the food it files a line
# under, and writes only the columns it changes.

KEPT_EGGS = "00000000-0000-4000-8000-0600000000e1"


async def _waiting_count(real: RealDb, count: int) -> None:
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


async def _requests_while_held(
    real: RealDb,
    hold: Callable[[Tx], Awaitable[None]],
    *requests: tuple[str, str, Any],
) -> list[httpx.Response]:
    """``hold`` runs in an open transaction; each request is sent once the ones
    before it wait on a lock, and the transaction commits once all of them wait."""
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        outside = [contextvars.copy_context() for _ in requests]
        async with run(OWNER) as tx:
            await hold(tx)
            sent: list[asyncio.Task[httpx.Response]] = []
            for (method, path, body), context in zip(requests, outside, strict=True):
                url = path if path.startswith("/api/") else f"{API}{path}"
                sent.append(
                    asyncio.create_task(
                        client.request(method, url, json=body), context=context
                    )
                )
                await _waiting_count(real, len(sent))
        return list(await asyncio.wait_for(asyncio.gather(*sent), 30))


def _kept_eggs(real: RealDb) -> None:
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit) values (%s, %s, 'food', 'Free Range Eggs', "
        "'free range eggs', 'each')",
        (KEPT_EGGS, HOUSEHOLD_ID),
    )


def _merge_eggs(keep: str) -> Callable[[Tx], Awaitable[None]]:
    async def hold(tx: Tx) -> None:
        await foods_service.merge_foods(FoodsStore(tx), HOUSEHOLD_ID, keep, EGGS)

    return hold


def _lines_on_archived_foods(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select i.display_name from public.recipe_ingredients i "
        "join public.foods f on f.id = i.food_id where f.archived_at is not null "
        "union all select v.display_name from public.recipe_variant_overrides v "
        "join public.foods f on f.id = v.food_id where f.archived_at is not null"
    )


async def test_an_amount_edit_racing_a_merge_of_its_food_keeps_the_merge(
    kitchen: RealDb,
) -> None:
    """The Eggs line's amount is edited while Eggs is merged into
    Free Range Eggs. The edit waits for the merge's line lock, then writes only the
    amount: the line ends on the kept food with the new amount, and cooks."""
    _kept_eggs(kitchen)
    rid = (await omelette(kitchen))["id"]
    line = kitchen.scalar(
        "select id::text from public.recipe_ingredients where food_id = %s", (EGGS,)
    )
    (edited,) = await _requests_while_held(
        kitchen,
        _merge_eggs(KEPT_EGGS),
        ("PATCH", f"/recipes/{rid}/ingredients/{line}", {"amount": 6}),
    )
    assert edited.status_code == 200, edited.text
    assert kitchen.rows(
        "select food_id::text, amount::float8, unit from public.recipe_ingredients "
        "where id = %s",
        (line,),
    ) == [(KEPT_EGGS, 6.0, "each")]
    assert _lines_on_archived_foods(kitchen) == []
    cooked = await call(
        kitchen, OWNER_ID, "POST", f"/recipes/{rid}/cook", {"total_portions": 1}
    )
    assert cooked.status_code == 200, cooked.text


async def test_an_ingredient_add_racing_a_merge_of_its_food_is_unknown_food(
    kitchen: RealDb,
) -> None:
    """A line added naming Eggs while Eggs is merged away waits for the merge and is
    then refused as a write made after it is ("Unknown food."), never filed under
    the archived food."""
    _kept_eggs(kitchen)
    rid = (await omelette(kitchen))["id"]
    (added,) = await _requests_while_held(
        kitchen,
        _merge_eggs(KEPT_EGGS),
        ("POST", f"/recipes/{rid}/ingredients", {"food_id": EGGS, "amount": 1}),
    )
    assert (added.status_code, added.json()["detail"]) == (422, "Unknown food.")
    assert _lines_on_archived_foods(kitchen) == []
    assert kitchen.scalar(
        "select count(*) from public.recipe_ingredients where recipe_id = %s", (rid,)
    ) == 2  # fmt: skip


LEEK = "00000000-0000-4000-8000-0600000000f1"


def _leek(real: RealDb) -> None:
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit) values (%s, %s, 'food', 'Leek', 'leek', 'g')",
        (LEEK, HOUSEHOLD_ID),
    )


async def _delete_leek(tx: Tx) -> None:
    await tx.execute("delete from public.foods where id = %s", (LEEK,))


def _import_lines(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select i.display_name, i.food_id::text, f.archived_at is not null "
        "from public.recipe_ingredients i join public.foods f on f.id = i.food_id"
    )


async def _while_held[T](
    real: RealDb,
    hold: Callable[[Tx], Awaitable[None]],
    write: Callable[[], Coroutine[Any, Any, T]],
) -> T:
    """``_requests_while_held`` for a service call (the agent's and the shared
    import have no route of their own here): ``write`` is started once ``hold``
    runs, and the hold commits once it waits on a lock."""
    outside = contextvars.copy_context()
    async with run(OWNER) as tx:
        await hold(tx)
        task = asyncio.create_task(write(), context=outside)
        await _waiting_count(real, 1)
    return await asyncio.wait_for(task, 30)


async def test_a_text_import_racing_a_merge_of_its_food_files_the_line_on_the_kept_food(
    kitchen: RealDb,
) -> None:
    """A pasted recipe naming eggs is imported while Eggs is merged
    into Free Range Eggs. The import holds the food it found (key share), waits
    for the merge, reads the name again and files the line on the kept food, as an
    import sent after the merge does; never on the archived one."""
    _kept_eggs(kitchen)
    (made,) = await _requests_while_held(
        kitchen,
        _merge_eggs(KEPT_EGGS),
        ("POST", "/imports/text", {"text": "Shakshuka\n4 eggs\n1. Simmer"}),
    )
    assert made.status_code == 200, made.text
    assert made.json()["recipe_name"] == "Shakshuka"
    assert _lines_on_archived_foods(kitchen) == []
    assert _import_lines(kitchen) == [("Free Range Eggs", KEPT_EGGS, False)]


async def test_a_text_import_racing_a_delete_of_its_food_makes_it_again(
    kitchen: RealDb,
) -> None:
    """The food a pasted line found is deleted before the line is
    filed. The import makes the food again, as one sent after the delete does,
    never a foreign-key 500."""
    _leek(kitchen)
    (made,) = await _requests_while_held(
        kitchen,
        _delete_leek,
        ("POST", "/imports/text", {"text": "Leek pie\n200 g leek\n1. Bake"}),
    )
    assert made.status_code == 200, made.text
    ((name, food_id, archived),) = _import_lines(kitchen)
    assert (name, archived) == ("leek", False)
    assert food_id != LEEK


async def test_an_agent_text_import_racing_a_merge_by_id_is_unknown_food(
    kitchen: RealDb,
) -> None:
    """The agent's import names Eggs by id while Eggs is merged away.
    It waits for the merge and is refused "Unknown food.", as the same import
    after the merge is; no draft and no line on the archived food is left."""
    _kept_eggs(kitchen)

    async def agent_import() -> object:
        try:
            return await service.import_recipe_from_text(
                OWNER,
                household_id=HOUSEHOLD_ID,
                creator_id=OWNER_ID,
                text="Omelette\n2 eggs",
                lines=[service.ImportLine(name="eggs", food_id=EGGS, amount=2)],
            )
        except service.RecipeInputError as err:
            return err.detail

    assert await _while_held(kitchen, _merge_eggs(KEPT_EGGS), agent_import) == (
        "Unknown food."
    )
    assert kitchen.scalar("select count(*) from public.recipes") == 0
    assert _lines_on_archived_foods(kitchen) == []


async def test_a_shared_import_racing_a_merge_of_a_matched_food_files_on_the_kept_food(
    kitchen: RealDb,
) -> None:
    """A shared recipe whose Eggs line matched the household's Eggs
    is imported while Eggs is merged away: the line lands on the kept food."""
    _kept_eggs(kitchen)
    food = dict.fromkeys(
        (
            "calories",
            "protein_g",
            "carbs_g",
            "fat_g",
            "fiber_g",
            "sugar_g",
            "saturated_fat_g",
            "alcohol_g",
            "caffeine_mg",
            "grams_per_ml",
            "grams_per_each",
        )
    )
    doc = {
        "name": "Frittata",
        "portions": 2,
        "instructions": None,
        "tags": [],
        "ingredients": [
            {"food_name": "Eggs", "amount": 4, "unit": "each", "food": food}
        ],
    }

    async def shared_import() -> service.SharedImportResult:
        async with run(OWNER) as tx:
            return await service.import_shared_document(tx, HOUSEHOLD_ID, OWNER_ID, doc)

    done = await _while_held(kitchen, _merge_eggs(KEPT_EGGS), shared_import)
    assert [(x.food_id, x.status) for x in done.ingredients] == [(KEPT_EGGS, "matched")]
    assert _lines_on_archived_foods(kitchen) == []


async def test_a_shared_import_losing_a_new_food_s_name_to_a_food_add_is_try_again(
    kitchen: RealDb,
) -> None:
    """A shared recipe naming Saffron, which the
    household has not got, is imported while a one-food write (an ingredient add)
    makes Saffron. The import loses the name to it: a 409 "Try again" with
    nothing saved, never a 500, and the retry files its line on that Saffron."""
    food = dict.fromkeys(
        (
            "calories",
            "protein_g",
            "carbs_g",
            "fat_g",
            "fiber_g",
            "sugar_g",
            "saturated_fat_g",
            "alcohol_g",
            "caffeine_mg",
            "grams_per_ml",
            "grams_per_each",
        )
    )
    doc = {
        "name": "Paella",
        "portions": 2,
        "instructions": None,
        "tags": [],
        "ingredients": [
            {"food_name": "Saffron", "amount": 1, "unit": "g", "food": food}
        ],
    }
    saffron = "00000000-0000-4000-8000-060000000071"

    async def add_saffron(tx: Tx) -> None:
        await tx.execute(
            "insert into public.foods (id, household_id, kind, name, "
            "normalized_name, default_unit) values "
            "(%s, %s, 'food', 'Saffron', 'saffron', 'g')",
            (saffron, HOUSEHOLD_ID),
        )

    async def shared_import() -> service.SharedImportResult:
        async with run(OWNER) as tx:
            return await service.import_shared_document(tx, HOUSEHOLD_ID, OWNER_ID, doc)

    with pytest.raises(ApiError) as lost:
        await _while_held(kitchen, add_saffron, shared_import)
    assert (lost.value.code, lost.value.detail) == (Code.conflict, CONCURRENT_CHANGE)
    assert (
        kitchen.scalar("select count(*) from public.recipes where name = 'Paella'") == 0
    )
    again = await shared_import()
    assert [(x.food_id, x.status) for x in again.ingredients] == [(saffron, "matched")]


async def _stock_up(food_id: str, amount: float, unit: str) -> None:
    await kitchen_service.apply_movement(
        OWNER,
        kitchen_service.MovementInput(
            household_id=HOUSEHOLD_ID,
            food_id=food_id,
            delta=amount,
            unit=unit,
            reason="adjust",
            location_id=FRIDGE,
        ),
    )


def _stock_of(real: RealDb) -> dict[str, float]:
    return {
        food: float(total)
        for food, total in real.rows(
            "select food_id::text, sum(amount)::float8 from public.fridge_items "
            "where household_id = %s group by food_id",
            (HOUSEHOLD_ID,),
        )
    }


def _cook_draws(real: RealDb) -> dict[str, float]:
    return {
        food: float(total)
        for food, total in real.rows(
            "select food_id::text, sum(delta)::float8 from public.stock_movements "
            "where reason = 'cook' group by food_id"
        )
    }


async def test_a_cook_racing_a_merge_of_its_food_never_deadlocks(
    kitchen: RealDb,
) -> None:
    """Custard draws Milk, then Eggs. The cook holds its foods (key
    share, by id: Eggs, then Milk) before any fridge item, so while it waits for
    Milk a merge of Eggs waits for the cook at Eggs, and both go through in turn.
    Before, the cook locked the items first and then each food: it waited for Milk
    holding the egg items the merge was repointing, then for Eggs, which the merge
    held: a deadlock, "Try again." or a 409."""
    _kept_eggs(kitchen)
    made = await call(
        kitchen, OWNER_ID, "POST", "/recipes", {"name": "Custard", "yield_portions": 1}
    )
    rid = made.json()["id"]
    for food, amount, unit in ((MILK, 100, "ml"), (EGGS, 2, "each")):
        added = await call(
            kitchen,
            OWNER_ID,
            "POST",
            f"/recipes/{rid}/ingredients",
            {"food_id": food, "amount": amount, "unit": unit},
        )
        assert added.status_code == 201, added.text
    await _stock_up(MILK, 500, "ml")
    await _stock_up(EGGS, 6, "each")

    async def hold_milk(tx: Tx) -> None:
        await tx.execute(
            "select id from public.foods where id = %s for update", (MILK,)
        )

    cooked, merged = await _requests_while_held(
        kitchen,
        hold_milk,
        ("POST", f"/recipes/{rid}/cook", {"total_portions": 1}),
        ("POST", "/api/v1/foods/merges", {"keep_id": KEPT_EGGS, "drop_id": EGGS}),
    )
    assert cooked.status_code == 200, cooked.text
    assert cooked.json()["shortfalls"] == []
    assert merged.status_code == 200, merged.text
    assert _stock_of(kitchen) == {MILK: 400.0, KEPT_EGGS: 4.0}


async def test_a_cook_waiting_on_a_merge_of_its_food_cooks_from_the_kept_food(
    kitchen: RealDb,
) -> None:
    """A cook sent while Eggs is being merged into Free Range Eggs
    waits for the merge at Eggs, reads its lines again and cooks the repointed line
    from the kept food's stock, as a cook sent after the merge does; never
    "Unknown food."."""
    _kept_eggs(kitchen)
    rid = (await omelette(kitchen))["id"]
    await _stock_up(EGGS, 6, "each")
    await _stock_up(MILK, 500, "ml")
    (cooked,) = await _requests_while_held(
        kitchen,
        _merge_eggs(KEPT_EGGS),
        ("POST", f"/recipes/{rid}/cook", {"total_portions": 2}),
    )
    assert cooked.status_code == 200, cooked.text
    assert cooked.json()["shortfalls"] == []
    assert _cook_draws(kitchen) == {KEPT_EGGS: -4.0, MILK: -100.0}
    assert _stock_of(kitchen) == {KEPT_EGGS: 2.0, MILK: 400.0}


async def test_a_recipe_grocery_add_racing_a_merge_of_its_food_files_on_the_kept_food(
    kitchen: RealDb,
) -> None:
    """The same race on the grocery list: the recipe's remainder is read
    while Eggs is merged away. Its Eggs line holds the food before it is filed,
    reads the recipe line again (the merge repointed it to Free Range Eggs) and
    is filed under the kept food, never a grocery line on the archived
    food and never a refusal after the lines before it went on."""
    _kept_eggs(kitchen)
    rid = (await omelette(kitchen))["id"]
    (added,) = await _requests_while_held(
        kitchen,
        _merge_eggs(KEPT_EGGS),
        ("POST", f"/recipes/{rid}/grocery", {"store_id": STORE, "total_portions": 2}),
    )
    assert added.status_code == 200, added.text
    assert [(r["display_name"], r["food_id"]) for r in added.json()["added"]] == [
        ("Eggs", KEPT_EGGS),
        ("Milk", MILK),
    ]
    assert (
        kitchen.rows(
            "select l.display_name from public.grocery_lines l join public.foods f "
            "on f.id = l.food_id where f.archived_at is not null"
        )
        == []
    )


def _list_lines(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select food_id::text, count(*)::int from public.grocery_lines "
        "group by food_id order by food_id"
    )


async def test_a_recipe_whose_food_was_deleted_from_saved_still_goes_on_the_list(
    kitchen: RealDb,
) -> None:
    """Milk is deleted from the Saved list (archived, no race) and
    the Omelette keeps its Milk line, as TypeScript's Saved delete leaves it. The
    whole recipe still goes on the list with every line, as on d9caf985, and a
    second add does the same: never "Unknown food." after the Eggs line, which
    would leave a partial add behind on every retry."""
    rid = (await omelette(kitchen))["id"]
    deleted = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/api/v1/foods/saved-archives",
        {"food_ids": [MILK]},
    )
    assert deleted.status_code == 200, deleted.text
    add = ("POST", f"/recipes/{rid}/grocery", {"store_id": STORE, "total_portions": 2})
    for _ in range(2):
        added = await call(kitchen, OWNER_ID, *add)
        assert added.status_code == 200, added.text
        assert [r["display_name"] for r in added.json()["added"]] == ["Eggs", "Milk"]
    assert _list_lines(kitchen) == sorted([(EGGS, 2), (MILK, 2)])


_DELETE_STORE = "delete from public.grocery_stores where id = %s"
_DELETE_SECTION = "delete from public.grocery_sections where id = %s"


@pytest.mark.parametrize(
    ("delete_sql", "row", "refusal"),
    [
        (_DELETE_STORE, SECOND_STORE, "Unknown store."),
        (_DELETE_SECTION, SECOND_OTHER, "Unknown section."),
    ],
    ids=["store", "section"],
)
async def test_a_recipe_grocery_add_racing_a_delete_of_its_store_or_section_is_refused(
    kitchen: RealDb, delete_sql: LiteralString, row: str, refusal: str
) -> None:
    """The whole recipe goes on the Market's list while the
    Market (or the section its lines are filed into) is deleted. Each line holds
    the store, then the section, after its food (as the kitchen's add does) and
    is refused in place, as an add sent after the delete is, never a foreign-key
    500."""
    rid = (await omelette(kitchen))["id"]

    async def delete(tx: Tx) -> None:
        await tx.execute(delete_sql, (row,))

    (added,) = await _requests_while_held(
        kitchen,
        delete,
        (
            "POST",
            f"/recipes/{rid}/grocery",
            {"store_id": SECOND_STORE, "total_portions": 2},
        ),
    )
    assert (added.status_code, added.json()["detail"]) == (422, refusal)
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 0


async def test_a_grocery_add_racing_a_delete_of_its_section_is_unknown_section(
    kitchen: RealDb,
) -> None:
    """The kitchen's own add (which the ingredient
    add-to-grocery and the week's missing foods go through) files Eggs into the
    Market's Other section while that section is deleted. It holds the section
    after the store and is refused "Unknown section." in place, never a
    foreign-key 500."""

    async def delete(tx: Tx) -> None:
        await tx.execute(_DELETE_SECTION, (SECOND_OTHER,))

    (added,) = await _requests_while_held(
        kitchen,
        delete,
        (
            "POST",
            "/api/v1/kitchen/grocery-lines",
            {"kind": "food", "food_id": EGGS, "store_id": SECOND_STORE},
        ),
    )
    assert (added.status_code, added.json()["detail"]) == (422, "Unknown section.")
    assert kitchen.scalar("select count(*) from public.grocery_lines") == 0


@pytest.mark.parametrize(
    ("body", "deleted"),
    [
        ({"section": "Dairy"}, DAIRY),
        ({"store_id": SECOND_STORE}, SECOND_OTHER),
    ],
    ids=["section", "store"],
)
async def test_a_line_moved_into_a_section_deleted_meanwhile_is_unknown_section(
    kitchen: RealDb, body: dict[str, str], deleted: str
) -> None:
    """The line sheet moves Eggs from Produce
    into Dairy (or to the Market, filed in its Other) while that section is
    deleted. The edit holds the section after the store, as an add does, and is
    refused "Unknown section." in place, never a foreign-key 500; the line stays
    where it was."""
    line = "00000000-0000-4000-8000-070000000001"
    kitchen.execute(
        "insert into public.grocery_lines (id, household_id, store_id, section_id, "
        "kind, display_name, amount, unit, food_id, checked, source) values "
        "(%s, %s, %s, %s, 'food', 'Eggs', 6, 'each', %s, false, 'manual')",
        (line, HOUSEHOLD_ID, STORE, PRODUCE, EGGS),
    )

    async def delete(tx: Tx) -> None:
        await tx.execute(_DELETE_SECTION, (deleted,))

    (edited,) = await _requests_while_held(
        kitchen,
        delete,
        ("PATCH", f"/api/v1/kitchen/grocery-lines/{line}", body),
    )
    assert (edited.status_code, edited.json()["detail"]) == (422, "Unknown section.")
    assert kitchen.rows(
        "select store_id::text, section_id::text from public.grocery_lines "
        "where id = %s",
        (line,),
    ) == [(STORE, PRODUCE)]


async def test_a_bulk_delete_racing_an_ingredient_add_naming_its_food_both_go_through(
    kitchen: RealDb,
) -> None:
    """A member's ingredient add naming Flour holds the recipe
    when a Saved bulk delete of Flour and that recipe starts. Both go through in
    turn, as d9caf985 let them, never "Try again"."""
    rid = (await omelette(kitchen))["id"]

    async def edit_holds_the_recipe(tx: Tx) -> None:
        await tx.execute(
            "select id from public.recipes where id = %s for no key update", (rid,)
        )

    added, deleted = await _requests_while_held(
        kitchen,
        edit_holds_the_recipe,
        ("POST", f"/recipes/{rid}/ingredients", {"food_id": FLOUR, "amount": 50}),
        (
            "POST",
            "/api/v1/foods/saved-archives",
            {"food_ids": [FLOUR], "recipe_ids": [rid]},
        ),
    )
    assert added.status_code == 201, added.text
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"status": "applied", "count": 2}
    assert kitchen.scalar("select count(*) from public.recipes") == 0
    assert kitchen.scalar(
        "select archived_at is not null from public.foods where id = %s", (FLOUR,)
    )


async def test_a_save_that_loses_to_a_discard_of_the_draft_is_not_found(
    kitchen: RealDb,
) -> None:
    """The draft is discarded while its Save waits for the
    recipe's lock. The Save then answers as one sent after the discard does (404),
    never a refusal with no words."""
    rid = (await omelette(kitchen))["id"]
    kitchen.execute(
        "update public.recipes set verification = 'unverified', "
        "draft_expires_at = now() + interval '7 days' where id = %s",
        (rid,),
    )

    async def discard(tx: Tx) -> None:
        db = service.Db(OWNER, tx)
        assert await db.delete_draft(HOUSEHOLD_ID, rid)

    (saved,) = await _requests_while_held(
        kitchen, discard, ("POST", f"/recipes/{rid}/save", None)
    )
    assert saved.status_code == 404, saved.text
    after = await call(kitchen, OWNER_ID, "POST", f"/recipes/{rid}/save")
    assert after.status_code == 404, after.text


# ---- a version change racing a delete of its recipe or of its line
#
# A version change reads the recipe and its lines without a lock, then holds the
# recipe (key share), the food, and the base line it is about (key share) before
# its own row. A delete that commits meanwhile leaves it the sequential answer.


def _version_change(action: str, line: str | None) -> dict[str, Any]:
    if action == "add":
        return {"action": "add", "food_id": FLOUR, "amount": 50, "unit": "g"}
    if action == "food":
        return {"action": "food", "ingredient_id": line, "food_id": FLOUR}
    if action == "remove":
        return {"action": "remove", "ingredient_id": line}
    return {"action": "amount", "ingredient_id": line, "amount": 6}


@pytest.mark.parametrize("action", ["amount", "remove", "food", "add"])
async def test_a_version_change_racing_a_delete_of_its_recipe_is_unknown_recipe(
    kitchen: RealDb, action: str
) -> None:
    """The recipe is deleted while a version change waits for it. The
    change then answers as one sent after the delete does, never a server error."""
    rid = (await omelette(kitchen))["id"]
    line = kitchen.scalar(
        "select id::text from public.recipe_ingredients where food_id = %s", (EGGS,)
    )

    async def delete(tx: Tx) -> None:
        assert await service.Db(OWNER, tx).delete_recipe(HOUSEHOLD_ID, rid)

    (changed,) = await _requests_while_held(
        kitchen,
        delete,
        ("POST", f"/recipes/{rid}/variants/me/changes", _version_change(action, line)),
    )
    assert (changed.status_code, changed.json()["detail"]) == (422, "Unknown recipe.")
    assert kitchen.scalar("select count(*) from public.recipe_variant_overrides") == 0
    after = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"/recipes/{rid}/variants/me/changes",
        _version_change(action, line),
    )
    assert after.status_code == 404, after.text


@pytest.mark.parametrize("action", ["amount", "remove", "food"])
async def test_a_version_change_racing_a_remove_of_its_line_is_unknown_ingredient(
    kitchen: RealDb, action: str
) -> None:
    """The Eggs line is removed while a version change of that line
    waits for it. The change then answers as one sent after the remove does."""
    rid = (await omelette(kitchen))["id"]
    line = kitchen.scalar(
        "select id::text from public.recipe_ingredients where food_id = %s", (EGGS,)
    )

    async def remove(tx: Tx) -> None:
        assert await service.Db(OWNER, tx).delete_ingredient(HOUSEHOLD_ID, line)

    (changed,) = await _requests_while_held(
        kitchen,
        remove,
        ("POST", f"/recipes/{rid}/variants/me/changes", _version_change(action, line)),
    )
    refusal = "Unknown ingredient: use the id of one of the recipe's ingredients."
    assert (changed.status_code, changed.json()["detail"]) == (422, refusal)
    assert kitchen.scalar("select count(*) from public.recipe_variant_overrides") == 0
    after = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"/recipes/{rid}/variants/me/changes",
        _version_change(action, line),
    )
    assert (after.status_code, after.json()["detail"]) == (422, refusal)


async def test_a_portion_set_racing_a_delete_of_its_recipe_is_unknown_recipe(
    kitchen: RealDb,
) -> None:
    """The same pattern on the portion row: the recipe is deleted while the
    viewer's portion waits for it, and the write is refused, never a server error."""
    rid = (await omelette(kitchen))["id"]

    async def delete(tx: Tx) -> None:
        assert await service.Db(OWNER, tx).delete_recipe(HOUSEHOLD_ID, rid)

    (portion,) = await _requests_while_held(
        kitchen,
        delete,
        ("PUT", f"/recipes/{rid}/portions/me", {"portion_count": 2}),
    )
    assert (portion.status_code, portion.json()["detail"]) == (422, "Unknown recipe.")
    assert kitchen.scalar("select count(*) from public.recipe_portions") == 0


async def test_a_meal_of_a_recipe_racing_a_delete_of_the_recipe_is_refused(
    kitchen: RealDb,
) -> None:
    """A meal logging a portion of the recipe takes its snapshot ``for share``, so it
    waits for the delete and then finds no recipe: it is refused and nothing is
    stored (the two run one after the other)."""
    rid = (await omelette(kitchen))["id"]

    async def delete(tx: Tx) -> None:
        assert await service.Db(OWNER, tx).delete_recipe(HOUSEHOLD_ID, rid)

    (logged,) = await _requests_while_held(
        kitchen,
        delete,
        (
            "POST",
            "/api/v1/nutrition/meals",
            {
                "meal_type": "lunch",
                "description": "Omelette",
                "items": [{"recipe_id": rid, "portions": 1}],
            },
        ),
    )
    assert (logged.status_code, logged.json()["detail"]) == (422, "Unknown recipe.")
    assert kitchen.scalar("select count(*) from public.meals") == 0


# ----------------------------------------------------------------------
# Log
#
# A recipe logged for people (``POST /api/v1/recipes/recipes/{id}/log``,
# ``service.log_recipe_for_people``): one meal per person per day, each from that
# person's own version, in the household's own logs, every day or none.
# ----------------------------------------------------------------------

FOURTH_ID = "00000000-0000-4000-8000-010000000005"

# What a portion comes to: eggs 140 kcal per 100 g (an egg is 50 g), milk 60 kcal per
# 100 ml. The base omelette is 4 eggs and 100 ml for 2 portions, so a portion is
# 100 g of egg and 50 ml of milk: 170 kcal. The member's version has 6 eggs (3 an
# portion): 240 kcal.
BASE_PORTION_KCAL = 170
MEMBER_PORTION_KCAL = 240


def _seed(real: RealDb) -> None:
    real.execute(
        "update public.foods set calories = 140, protein_g = 12, carbs_g = 1, "
        "fat_g = 10 where id = %s",
        (EGGS,),
    )
    real.execute(
        "update public.foods set nutrition_basis = '100ml', calories = 60, "
        "protein_g = 3, carbs_g = 5, fat_g = 3 where id = %s",
        (MILK,),
    )


def _fourth_member(real: RealDb, zone: str | None = None) -> None:
    real.execute(
        "insert into public.users (id, email) values (%s, 'fay@example.invalid')",
        (FOURTH_ID,),
    )
    real.execute(
        "insert into public.household_members "
        "(household_id, user_id, role, display_name) values (%s, %s, 'member', 'Fay')",
        (HOUSEHOLD_ID, FOURTH_ID),
    )
    if zone is not None:
        real.execute(
            "insert into public.profiles (user_id, timezone) values (%s, %s)",
            (FOURTH_ID, zone),
        )


async def _members_version(real: RealDb, recipe_id: str) -> None:
    lines = (await call(real, MEMBER_ID, "GET", f"/recipes/{recipe_id}")).json()[
        "lines"
    ]
    eggs = next(x for x in lines if x["display_name"] == "Eggs")
    changed = await call(
        real,
        MEMBER_ID,
        "POST",
        f"/recipes/{recipe_id}/variants/me/changes",
        {"action": "amount", "ingredient_id": eggs["id"], "amount": 6, "unit": "each"},
    )
    assert changed.status_code == 201, changed.text


async def _log(
    real: RealDb, recipe_id: str, person: str = OWNER_ID, **body: Any
) -> httpx.Response:
    sent: dict[str, Any] = {
        "date": plan_day(1),
        "meal_type": "dinner",
        "people": [{"member_id": OWNER_ID, "portions": 1}],
        **body,
    }
    return await call(real, person, "POST", f"/recipes/{recipe_id}/log", sent)


def _meals(real: RealDb, user_id: str | None = None) -> list[tuple[Any, ...]]:
    where = "" if user_id is None else f"where user_id = '{user_id}'"
    return real.rows(
        "select user_id::text, meal_type, calories, to_char(logged_at at time zone "  # noqa: S608 - a fixed id
        "'UTC', 'YYYY-MM-DD\"T\"HH24:MI'), log_batch_id is not null "
        f"from public.meals {where} order by logged_at, user_id"
    )


async def test_a_recipe_log_writes_each_person_their_own_meal(kitchen: RealDb) -> None:
    """Three of four people, two of them on different versions, one logged into
    another member's log: each meal carries that person's version at their
    portions, and the same stored figures a hand log of the portion makes."""
    _seed(kitchen)
    _fourth_member(kitchen)
    rid = (await omelette(kitchen))["id"]
    await _members_version(kitchen, rid)
    res = await _log(
        kitchen,
        rid,
        ADMIN_ID,
        people=[
            {"member_id": OWNER_ID, "portions": 2},
            {"member_id": MEMBER_ID, "portions": 1},
            {"member_id": FOURTH_ID, "portions": 1.5},
        ],
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["log_batch_id"] is None
    assert len(body["meal_ids"]) == 3
    assert _meals(kitchen) == [
        (OWNER_ID, "dinner", 2 * BASE_PORTION_KCAL, f"{plan_day(1)}T12:00", False),
        (MEMBER_ID, "dinner", MEMBER_PORTION_KCAL, f"{plan_day(1)}T12:00", False),
        (FOURTH_ID, "dinner", 255, f"{plan_day(1)}T12:00", False),
    ]
    # The admin's own log holds nothing: the meals are the people's.
    assert _meals(kitchen, ADMIN_ID) == []
    for user_id, portions in ((OWNER_ID, 2), (MEMBER_ID, 1), (FOURTH_ID, 1.5)):
        by_hand = await nutrition.meal_write_from_items(
            OWNER,
            HOUSEHOLD_ID,
            [nutrition.MealItemSpec(recipe_id=rid, portions=portions)],
            None,
            user_id,
        )
        stored = kitchen.rows(
            "select mi.calories::float8, mi.protein_g::float8, mi.carbs_g::float8, "
            "mi.fat_g::float8, mi.portions::float8, mi.recipe_version, "
            "m.calories::float8, m.protein_g::float8 "
            "from public.meal_items mi join public.meals m on m.id = mi.meal_id "
            "where m.user_id = %s",
            (user_id,),
        )
        (item,) = by_hand.items
        assert stored == [
            (
                item["calories"],
                item["protein_g"],
                item["carbs_g"],
                item["fat_g"],
                portions,
                None,
                by_hand.totals["calories"],
                by_hand.totals["protein_g"],
            )
        ]


async def test_a_log_over_days_shares_one_batch_and_a_single_day_has_none(
    kitchen: RealDb,
) -> None:
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    through = plan_day(3)
    res = await _log(
        kitchen,
        rid,
        through=through,
        people=[
            {"member_id": OWNER_ID, "portions": 1},
            {"member_id": MEMBER_ID, "portions": 1},
        ],
    )
    assert res.status_code == 201, res.text
    assert len(res.json()["meal_ids"]) == 6
    batch = res.json()["log_batch_id"]
    assert batch is not None
    assert kitchen.rows("select distinct log_batch_id::text from public.meals") == [
        (batch,)
    ]
    assert [m[3] for m in _meals(kitchen, OWNER_ID)] == [
        f"{plan_day(d)}T12:00" for d in (1, 2, 3)
    ]
    # `through` equal to the day is one day: no batch.
    one = await _log(kitchen, rid, date=plan_day(5), through=plan_day(5))
    assert one.status_code == 201, one.text
    assert one.json()["log_batch_id"] is None


class _Ahead:
    """A day this many days after the day the test runs on, so no refusal below
    depends on a calendar date that ages out (the server reads the same clock, in
    each person's zone: a date a few days past a limit stays past it)."""

    def __init__(self, days: int) -> None:
        self.days = days


_REFUSED: list[tuple[str, dict[str, Any], int, str]] = [
    ("no people", {"people": []}, 422, "Pick at least one person"),
    (
        "a repeated person",
        {
            "people": [
                {"member_id": OWNER_ID, "portions": 1},
                {"member_id": OWNER_ID.upper(), "portions": 2},
            ]
        },
        422,
        "List each person once",
    ),
    (
        "portions of zero",
        {"people": [{"member_id": OWNER_ID, "portions": 0}]},
        422,
        "portions greater than zero",
    ),
    (
        "negative portions",
        {"people": [{"member_id": OWNER_ID, "portions": -1}]},
        422,
        "portions greater than zero",
    ),
    (
        "portions over 999",
        {"people": [{"member_id": OWNER_ID, "portions": 1000}]},
        422,
        "999 portions",
    ),
    (
        "a person who is not a member",
        {"people": [{"member_id": OTHER_OWNER_ID, "portions": 1}]},
        403,
        "Pick people who are in the household.",
    ),
    (
        "a household-less user",
        {"people": [{"member_id": LONER_ID, "portions": 1}]},
        403,
        "Pick people who are in the household.",
    ),
    (
        "an id that is no uuid",
        {"people": [{"member_id": "nobody", "portions": 1}]},
        422,
        "",
    ),
    ("a made-up meal", {"meal_type": "brunch"}, 422, "meal_type must be one of"),
    ("an empty meal", {"meal_type": ""}, 422, "meal_type must be one of"),
    ("a date with a time", {"date": "2026-12-14T08:00"}, 422, "date must be a date"),
    ("a date in words", {"date": "tomorrow"}, 422, "date must be a date"),
    ("a date that is none", {"date": "2026-02-30"}, 422, "date is invalid"),
    ("a day before through", {"through": "2020-01-01"}, 422, "through must not be"),
    ("through in words", {"through": "later"}, 422, "through must be a date"),
    (
        "a range over 62 days",
        # From the default first day, tomorrow: 71 days.
        {"through": _Ahead(71)},
        422,
        "through must be within 62 days",
    ),
    (
        "a first day over a year ahead",
        {"date": _Ahead(400), "through": _Ahead(401)},
        422,
        "date is more than a year ahead",
    ),
    (
        "a last day over a year ahead",
        {"date": _Ahead(360), "through": _Ahead(368)},
        422,
        "through is more than a year ahead",
    ),
    ("a very long key", {"submit_key": "k" * 201}, 422, "200 characters"),
]


@pytest.mark.parametrize(
    ("what", "change", "status", "detail"),
    _REFUSED,
    ids=[r[0] for r in _REFUSED],
)
async def test_a_recipe_log_refuses_what_it_cannot_place_and_stores_nothing(
    kitchen: RealDb, what: str, change: dict[str, Any], status: int, detail: str
) -> None:
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    sent = {
        key: plan_day(value.days) if isinstance(value, _Ahead) else value
        for key, value in change.items()
    }
    res = await _log(kitchen, rid, **sent)
    assert res.status_code == status, (what, res.text)
    if detail:
        assert detail in res.json()["detail"], (what, res.text)
    assert kitchen.scalar("select count(*) from public.meals") == 0
    assert kitchen.scalar("select count(*) from public.meal_items") == 0


async def test_a_recipe_log_of_a_missing_recipe_is_404_and_a_draft_is_refused(
    kitchen: RealDb,
) -> None:
    missing = await _log(kitchen, "00000000-0000-4000-8000-0000000000ff")
    assert missing.status_code == 404, missing.text
    rid = (await omelette(kitchen))["id"]
    kitchen.execute(
        "update public.recipes set verification = 'unverified', "
        "draft_expires_at = now() + interval '3 days' where id = %s",
        (rid,),
    )
    draft = await _log(kitchen, rid)
    assert (draft.status_code, draft.json()["detail"]) == (
        422,
        "That recipe is a draft; save it first.",
    )
    assert kitchen.scalar("select count(*) from public.meals") == 0
    other = await call(
        kitchen,
        OTHER_OWNER_ID,
        "POST",
        f"/recipes/{rid}/log",
        {
            "date": plan_day(1),
            "meal_type": "dinner",
            "people": [{"member_id": OTHER_OWNER_ID, "portions": 1}],
        },
    )
    assert other.status_code == 404, other.text


async def test_a_retry_with_the_submit_key_answers_the_stored_meals(
    kitchen: RealDb,
) -> None:
    """The first day's key already wrote a meal: nothing is written and that
    batch is answered, even when the range or the people differ; the keys
    are ``<submit key>:<member>:<day>``."""
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    both = [
        {"member_id": OWNER_ID, "portions": 1},
        {"member_id": MEMBER_ID, "portions": 1},
    ]
    first = await _log(
        kitchen, rid, through=plan_day(2), people=both, submit_key="sheet-1"
    )
    assert first.status_code == 201, first.text
    again = await _log(
        kitchen, rid, through=plan_day(2), people=both, submit_key="sheet-1"
    )
    assert again.status_code == 201, again.text
    assert again.json() == first.json()
    shorter = await _log(
        kitchen,
        rid,
        people=[{"member_id": OWNER_ID, "portions": 3}],
        submit_key="sheet-1",
    )
    assert shorter.status_code == 201, shorter.text
    assert shorter.json()["meal_ids"] == [first.json()["meal_ids"][0]]
    assert kitchen.scalar("select count(*) from public.meals") == 4
    assert kitchen.rows(
        "select idempotency_key from public.meals where user_id = %s order by 1",
        (OWNER_ID,),
    ) == [(f"sheet-1:{OWNER_ID}:{plan_day(d)}",) for d in (1, 2)]


async def test_two_logs_without_a_key_make_two_meals(kitchen: RealDb) -> None:
    """With no key every write still stores its own, so an identical second log is
    a second meal, for one day and for a range alike."""
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    one = [await _log(kitchen, rid) for _ in range(2)]
    assert {r.status_code for r in one} == {201}
    assert len({m for r in one for m in r.json()["meal_ids"]}) == 2
    assert kitchen.scalar("select count(*) from public.meals") == 2
    keys = [k for (k,) in kitchen.rows("select idempotency_key from public.meals")]
    assert all(k.startswith("log:") for k in keys)
    ranged = [
        await _log(kitchen, rid, date=plan_day(3), through=plan_day(4))
        for _ in range(2)
    ]
    assert len({m for r in ranged for m in r.json()["meal_ids"]}) == 4
    assert len({r.json()["log_batch_id"] for r in ranged}) == 2
    assert kitchen.scalar("select count(*) from public.meals") == 6


async def test_two_calls_with_one_key_answer_one_set_of_meals(kitchen: RealDb) -> None:
    """Two concurrent logs under one key: the second meets the unique key, rolls
    back whole and answers the first's meals."""
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    body: dict[str, Any] = {
        "through": plan_day(3),
        "submit_key": "race",
        "people": [
            {"member_id": OWNER_ID, "portions": 1},
            {"member_id": MEMBER_ID, "portions": 1},
        ],
    }
    first, second = await asyncio.gather(
        _log(kitchen, rid, **body), _log(kitchen, rid, **body)
    )
    assert (first.status_code, second.status_code) == (201, 201)
    assert sorted(first.json()["meal_ids"]) == sorted(second.json()["meal_ids"])
    assert len(first.json()["meal_ids"]) == 6
    assert kitchen.scalar("select count(*) from public.meals") == 6
    assert kitchen.scalar("select count(*) from public.meal_items") == 6


async def test_a_62_day_log_for_four_people_writes_248_meals_quickly(
    kitchen: RealDb,
) -> None:
    _seed(kitchen)
    _fourth_member(kitchen)
    rid = (await omelette(kitchen))["id"]
    people = [
        service.MemberPortion(m, 1) for m in (OWNER_ID, ADMIN_ID, MEMBER_ID, FOURTH_ID)
    ]
    first = plan_day(1)
    last = (
        clock.now().date().fromordinal(clock.now().date().toordinal() + 62)
    ).isoformat()
    started = time.perf_counter()
    logged = await service.log_recipe_for_people(
        OWNER,
        HOUSEHOLD_ID,
        rid,
        people,
        day=first,
        through=last,
        meal_type="lunch",
    )
    took = time.perf_counter() - started
    assert len(logged.meal_ids) == 248
    assert logged.log_batch_id is not None
    assert kitchen.scalar("select count(*) from public.meals") == 248
    assert kitchen.scalar("select count(*) from public.meal_items") == 248
    assert took < 2, took


async def test_a_log_lands_on_each_persons_own_day_and_noon(kitchen: RealDb) -> None:
    """The day is the person's own: noon in their zone (a bare date means noon),
    so a person in Tokyo gets 03:00 UTC and another in UTC gets 12:00."""
    _seed(kitchen)
    _fourth_member(kitchen, "Asia/Tokyo")
    rid = (await omelette(kitchen))["id"]
    res = await _log(
        kitchen,
        rid,
        people=[
            {"member_id": OWNER_ID, "portions": 1},
            {"member_id": FOURTH_ID, "portions": 1},
        ],
    )
    assert res.status_code == 201, res.text
    day = plan_day(1)
    assert [(m[0], m[3]) for m in _meals(kitchen)] == [
        (FOURTH_ID, f"{day}T03:00"),
        (OWNER_ID, f"{day}T12:00"),
    ]


async def test_an_offset_zone_members_meal_counts_on_their_own_day(
    kitchen: RealDb,
) -> None:
    """``+12:00`` is a zone ``validate_tz`` takes. Postgres would read it with the
    opposite sign (POSIX), so the member's noon on the day D, which is midnight UTC,
    would fall on D-1: Missing foods and the eaten read count it on D."""
    _seed(kitchen)
    _fourth_member(kitchen, "+12:00")
    rid = (await omelette(kitchen))["id"]
    day = plan_day(2)
    res = await _log(
        kitchen, rid, date=day, people=[{"member_id": FOURTH_ID, "portions": 1}]
    )
    assert res.status_code == 201, res.text
    assert sorted(await _missing(kitchen, day, day)) == ["Eggs", "Milk"]
    assert await _missing(kitchen, plan_day(1), plan_day(1)) == {}
    got = await _eaten(kitchen, rid, f"?date={day}")
    assert [(m["user_id"], m["day"]) for m in got["meals"]] == [(FOURTH_ID, day)]


async def test_a_recipe_edit_keeps_an_offset_zone_members_earlier_day_as_logged(
    kitchen: RealDb,
) -> None:
    """At 20:00 UTC it is already the next day at ``+05:00``. A meal on that member's
    today follows a recipe edit; the one on their yesterday, which Postgres' reading
    of ``+05:00`` as ``-05:00`` would take for today, stays as logged."""
    _seed(kitchen)
    _fourth_member(kitchen, "+05:00")
    rid = (await omelette(kitchen))["id"]
    real_today = clock.now().date()
    clock.pin_for_tests(
        datetime(real_today.year, real_today.month, real_today.day, 20, tzinfo=UTC)
    )
    try:
        local_today = plan_day(1)
        local_yesterday = plan_day(0)
        for day in (local_yesterday, local_today):
            res = await _log(
                kitchen, rid, date=day, people=[{"member_id": FOURTH_ID, "portions": 1}]
            )
            assert res.status_code == 201, res.text
        assert _kcal(kitchen, FOURTH_ID) == [BASE_PORTION_KCAL, BASE_PORTION_KCAL]
        await _set_eggs(kitchen, rid, 6)
    finally:
        clock.pin_for_tests(None)
    assert _kcal(kitchen, FOURTH_ID) == [BASE_PORTION_KCAL, MEMBER_PORTION_KCAL]


async def test_an_alias_zone_members_meal_follows_a_recipe_edit_and_reads_missing(
    kitchen: RealDb,
) -> None:
    """``US/Pacific-New`` is a zone ``validate_tz`` takes (an ICU alias) and Postgres
    does not know: the member's meal still follows a recipe edit (200, not a failed
    re-snapshot) and Missing foods still answers."""
    _seed(kitchen)
    _fourth_member(kitchen, "US/Pacific-New")
    rid = (await omelette(kitchen))["id"]
    day = plan_day(2)
    res = await _log(
        kitchen, rid, date=day, people=[{"member_id": FOURTH_ID, "portions": 1}]
    )
    assert res.status_code == 201, res.text
    await _set_eggs(kitchen, rid, 6)
    assert _kcal(kitchen, FOURTH_ID) == [MEMBER_PORTION_KCAL]
    assert sorted(await _missing(kitchen, day, day)) == ["Eggs", "Milk"]


async def test_a_log_for_a_past_day_is_allowed(kitchen: RealDb) -> None:
    rid = (await omelette(kitchen))["id"]
    res = await _log(kitchen, rid, date="2020-01-01")
    assert res.status_code == 201, res.text
    assert _meals(kitchen)[0][3] == "2020-01-01T12:00"


async def test_a_member_may_log_for_others_and_an_outsider_may_not(
    kitchen: RealDb,
) -> None:
    """Writing into another member's log is the recipe log's own door: any
    member of the household may do it for any member."""
    rid = (await omelette(kitchen))["id"]
    res = await _log(
        kitchen,
        rid,
        MEMBER_ID,
        people=[{"member_id": OWNER_ID, "portions": 1}],
    )
    assert res.status_code == 201, res.text
    assert [m[0] for m in _meals(kitchen)] == [OWNER_ID]
    outsider = await _log(kitchen, rid, LONER_ID)
    assert outsider.status_code in (403, 404), outsider.text
    assert today() == clock.now().date().isoformat()


async def test_the_recipe_log_is_held_to_the_recipe_edit_action_like_a_cook(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = (await omelette(kitchen))["id"]
    held = permissions.ROLE_ACTIONS

    def without(action: str) -> Mapping[str, tuple[str, ...]]:
        return MappingProxyType(
            {role: tuple(a for a in acts if a != action) for role, acts in held.items()}
        )

    monkeypatch.setattr(permissions, "ROLE_ACTIONS", without("recipe.edit"))
    refused = await _log(kitchen, rid, MEMBER_ID)
    assert refused.status_code == 403, refused.text
    cook = await call(
        kitchen, MEMBER_ID, "POST", f"/recipes/{rid}/cook", {"total_portions": 1}
    )
    assert cook.status_code == 403, cook.text
    assert _meals(kitchen) == []
    # Holding the meal action alone is not what the log asks for.
    monkeypatch.setattr(permissions, "ROLE_ACTIONS", without("nutrition.edit"))
    allowed = await _log(kitchen, rid, MEMBER_ID)
    assert allowed.status_code == 201, allowed.text


# ----------------------------------------------------------------------
# Resnapshot
#
# Linked edits: a recipe write that changes macros re-snapshots the recipe items
# of meals dated today or later, from each item's stored portions and the version it
# was logged with; earlier meals, other items and a hand edit of a meal stay.
# ----------------------------------------------------------------------

NUTRITION = "/api/v1/nutrition/meals"


async def _eat(
    real: RealDb,
    person: str,
    rid: str,
    day: str,
    portions: float = 1,
    version: str = "viewer",
    extra: list[dict[str, Any]] | None = None,
) -> str:
    made = await call(
        real,
        person,
        "POST",
        NUTRITION,
        {
            "meal_type": "dinner",
            "logged_at": day,
            "items": [{"recipe_id": rid, "portions": portions}, *(extra or [])],
            "recipe_version": version,
        },
    )
    assert made.status_code == 201, made.text
    return made.json()["id"] if "id" in made.json() else made.json()["meal_ids"][0]


def _eggs_line(real: RealDb, rid: str) -> str:
    return str(
        real.scalar(
            "select id::text from public.recipe_ingredients "
            "where recipe_id = %s and food_id = %s",
            (rid, EGGS),
        )
    )


async def _set_eggs(real: RealDb, rid: str, amount: float) -> None:
    changed = await call(
        real,
        OWNER_ID,
        "PATCH",
        f"/recipes/{rid}/ingredients/{_eggs_line(real, rid)}",
        {"amount": amount},
    )
    assert changed.status_code == 200, changed.text


def _kcal(real: RealDb, user_id: str) -> list[float]:
    return [
        float(k)
        for (k,) in real.rows(
            "select calories from public.meals where user_id = %s order by logged_at",
            (user_id,),
        )
    ]


def _rows_of(real: RealDb, user_id: str, day: str) -> list[Any]:
    return real.rows(
        "select to_jsonb(m)::text, (select coalesce(string_agg(to_jsonb(mi)::text, ','"
        " order by mi.sort_order), '') from public.meal_items mi where mi.meal_id = m.id)"
        " from public.meals m where m.user_id = %s and m.logged_at::date = %s::date",
        (user_id, day),
    )


async def test_an_ingredient_edit_updates_future_meals_and_leaves_earlier_ones(
    kitchen: RealDb,
) -> None:
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    await _eat(kitchen, OWNER_ID, rid, plan_day(-1))
    await _eat(kitchen, OWNER_ID, rid, today())
    await _eat(kitchen, OWNER_ID, rid, plan_day(3), portions=2)
    yesterday = _rows_of(kitchen, OWNER_ID, plan_day(-1))
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL, 170, 340]
    await _set_eggs(kitchen, rid, 8)
    # Four eggs a portion now: 200 g (280) and 50 ml of milk (30).
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL, 310, 620]
    assert _rows_of(kitchen, OWNER_ID, plan_day(-1)) == yesterday
    (item,) = kitchen.rows(
        "select mi.calories::float8, mi.protein_g::float8, mi.portions::float8 "
        "from public.meal_items mi join public.meals m on m.id = mi.meal_id "
        "where m.logged_at::date = %s::date",
        (plan_day(3),),
    )
    assert item == (620.0, 2 * (24 + 1.5), 2.0)


async def test_a_meals_totals_move_by_the_items_change_only(kitchen: RealDb) -> None:
    """A hand edit of the meal's total and its other items stay: the total
    moves by the recipe item's change, not to a fresh sum."""
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    meal = await _eat(
        kitchen,
        OWNER_ID,
        rid,
        plan_day(1),
        extra=[{"food_id": MILK, "amount": 100, "unit": "ml"}],
    )
    # Milk: 100 ml at 60 kcal per 100 ml, beside the omelette's 170.
    assert _kcal(kitchen, OWNER_ID) == [230]
    kitchen.execute(
        "update public.meals set calories = 999, protein_g = 50 where id = %s", (meal,)
    )
    await _set_eggs(kitchen, rid, 8)
    # The omelette item went from 170 to 310: +140, whatever the total held.
    assert _kcal(kitchen, OWNER_ID) == [1139]
    assert kitchen.scalar(
        "select protein_g::float8 from public.meals where id = %s", (meal,)
    ) == pytest.approx(50 + 12)
    (milk,) = kitchen.rows(
        "select mi.calories::float8 from public.meal_items mi "
        "where mi.meal_id = %s and mi.recipe_id is null",
        (meal,),
    )
    assert milk == (60.0,)


COFFEE = "00000000-0000-4000-8000-0600000000c1"


def _coffee(real: RealDb) -> None:
    """A food with a caffeine figure (40 mg per 100 g) that no other food has."""
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, calories, caffeine_mg) values "
        "(%s, %s, 'food', 'Coffee', 'coffee', 'g', 2, 40)",
        (COFFEE, HOUSEHOLD_ID),
    )


def _totals(real: RealDb, meal_id: str) -> tuple[Any, ...]:
    """Every nutrient total the meal stores, null where unknown."""
    columns = ", ".join(f"{k}::float8" for k in nutrition.NUTRIENTS)
    return real.rows(
        f"select {columns} from public.meals where id = %s",  # noqa: S608 - fixed names
        (meal_id,),
    )[0]


async def test_a_figure_that_becomes_unknown_leaves_the_meal_total_null_as_a_fresh_log_does(
    kitchen: RealDb,
) -> None:
    """Null means unknown, never zero: a future meal whose only item loses its
    caffeine figure reads caffeine null, as a fresh log of the recipe does."""
    _seed(kitchen)
    _coffee(kitchen)
    rid = (await omelette(kitchen))["id"]
    added = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"/recipes/{rid}/ingredients",
        {"food_id": COFFEE, "amount": 200, "unit": "g"},
    )
    assert added.status_code == 201, added.text
    meal = await _eat(kitchen, OWNER_ID, rid, plan_day(1))
    assert _totals(kitchen, meal)[nutrition.NUTRIENTS.index("caffeine_mg")] == 40
    gone = await call(
        kitchen, OWNER_ID, "DELETE", f"/recipes/{rid}/ingredients/{added.json()['id']}"
    )
    assert gone.status_code in (200, 204), gone.text
    fresh = await _eat(kitchen, OWNER_ID, rid, plan_day(2))
    assert _totals(kitchen, meal) == _totals(kitchen, fresh)
    assert _totals(kitchen, meal)[nutrition.NUTRIENTS.index("caffeine_mg")] is None


async def test_a_figure_that_becomes_unknown_keeps_what_the_meals_other_items_know(
    kitchen: RealDb,
) -> None:
    """The recipe item no longer knows its caffeine; the coffee beside it still
    does, so the total is that item's 40 mg, not zero and not null."""
    _seed(kitchen)
    _coffee(kitchen)
    rid = (await omelette(kitchen))["id"]
    added = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"/recipes/{rid}/ingredients",
        {"food_id": COFFEE, "amount": 200, "unit": "g"},
    )
    assert added.status_code == 201, added.text
    beside = [{"food_id": COFFEE, "amount": 100, "unit": "g"}]
    meal = await _eat(kitchen, OWNER_ID, rid, plan_day(1), extra=beside)
    assert _totals(kitchen, meal)[nutrition.NUTRIENTS.index("caffeine_mg")] == 80
    gone = await call(
        kitchen, OWNER_ID, "DELETE", f"/recipes/{rid}/ingredients/{added.json()['id']}"
    )
    assert gone.status_code in (200, 204), gone.text
    fresh = await _eat(kitchen, OWNER_ID, rid, plan_day(2), extra=beside)
    assert _totals(kitchen, meal) == _totals(kitchen, fresh)
    assert _totals(kitchen, meal)[nutrition.NUTRIENTS.index("caffeine_mg")] == 40


async def test_a_meal_logged_on_the_base_stays_on_it_and_a_version_follows_its_owner(
    kitchen: RealDb,
) -> None:
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    await _members_version(kitchen, rid)  # eggs: 6 each in the member's version
    await _eat(kitchen, MEMBER_ID, rid, plan_day(1), version="viewer")
    await _eat(kitchen, MEMBER_ID, rid, plan_day(2), version="base")
    assert _kcal(kitchen, MEMBER_ID) == [MEMBER_PORTION_KCAL, BASE_PORTION_KCAL]
    # The base takes 8 eggs; the member's own 6 stay, so only the base meal moves.
    await _set_eggs(kitchen, rid, 8)
    assert _kcal(kitchen, MEMBER_ID) == [MEMBER_PORTION_KCAL, 310]
    # The member's version changes to 8 eggs: their own meal follows, the base's not.
    lines = (await call(kitchen, MEMBER_ID, "GET", f"/recipes/{rid}")).json()["lines"]
    eggs = next(x for x in lines if x["display_name"] == "Eggs")
    set_up = await call(
        kitchen,
        MEMBER_ID,
        "POST",
        f"/recipes/{rid}/variants/me/changes",
        {"action": "amount", "ingredient_id": eggs["id"], "amount": 10, "unit": "each"},
    )
    assert set_up.status_code == 201, set_up.text
    assert _kcal(kitchen, MEMBER_ID) == [380, 310]
    # Going back to the base recipe puts the member's own meal on it.
    cleared = await call(kitchen, MEMBER_ID, "DELETE", f"/recipes/{rid}/variants/me")
    assert cleared.status_code == 200, cleared.text
    assert _kcal(kitchen, MEMBER_ID) == [310, 310]


async def test_a_future_meal_of_a_member_follows_a_reset_of_their_version(
    kitchen: RealDb,
) -> None:
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    await _members_version(kitchen, rid)
    await _eat(kitchen, MEMBER_ID, rid, plan_day(1))
    assert _kcal(kitchen, MEMBER_ID) == [MEMBER_PORTION_KCAL]
    preview = await call(
        kitchen, OWNER_ID, "GET", f"/recipes/{rid}/versions/{MEMBER_ID}/reset"
    )
    assert preview.status_code == 200, preview.text
    keys = preview.json()["row_keys"]
    reset = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"/recipes/{rid}/versions/{MEMBER_ID}/reset",
        {"row_keys": keys},
    )
    assert reset.status_code == 200, reset.text
    assert _kcal(kitchen, MEMBER_ID) == [BASE_PORTION_KCAL]


async def test_two_recipe_items_stay_within_two_calories_over_repeated_edits(
    kitchen: RealDb,
) -> None:
    """Calories are whole numbers: each item moves the total by its rounded change,
    so a meal of two recipe items never drifts further than 2 from a fresh sum."""
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    meal = await _eat(
        kitchen,
        OWNER_ID,
        rid,
        plan_day(1),
        portions=1.3,
        extra=[{"recipe_id": rid, "portions": 0.7}],
    )
    for amount in (4.3, 5.1, 3.7, 6.9, 4.45, 7.77, 4, 5.55, 4.01):
        await _set_eggs(kitchen, rid, amount)
        total = float(
            str(
                kitchen.scalar(
                    "select calories::float8 from public.meals where id = %s", (meal,)
                )
            )
        )
        items = kitchen.rows(
            "select calories::float8 from public.meal_items where meal_id = %s",
            (meal,),
        )
        assert abs(total - sum(round(c) for (c,) in items)) <= 2, (amount, total, items)


async def test_a_hand_edited_total_keeps_its_offset_exactly_over_repeated_edits(
    kitchen: RealDb,
) -> None:
    """The calorie total moves by each item's rounded change, never by an unrounded
    one and never to a fresh sum: whatever a hand edit put on the total stays as it
    was, to the calorie, and the total still holds the rounded sum of its items."""
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    meal = await _eat(
        kitchen,
        OWNER_ID,
        rid,
        plan_day(1),
        portions=1.3,
        extra=[{"recipe_id": rid, "portions": 0.7}],
    )
    kitchen.execute(
        "update public.meals set calories = calories + 500 where id = %s", (meal,)
    )

    def held() -> int:
        total = kitchen.scalar(
            "select calories::float8 from public.meals where id = %s", (meal,)
        )
        items = kitchen.rows(
            "select calories::float8 from public.meal_items where meal_id = %s",
            (meal,),
        )
        # JavaScript's Math.round, as the api stores the totals.
        return int(float(str(total))) - sum(math.floor(c + 0.5) for (c,) in items)

    offset = held()
    for amount in (4.3, 5.1, 3.7, 6.9, 4.45, 7.77, 4, 5.55, 4.01, 9.2, 4.6):
        await _set_eggs(kitchen, rid, amount)
        assert held() == offset, amount


async def test_a_hand_log_racing_a_recipe_edit_ends_with_the_new_numbers(
    kitchen: RealDb,
) -> None:
    """The edit holds the recipe while a hand log of a portion waits for it: the log
    then reads the edited recipe (the two run one after the other)."""
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]

    async def edit(tx: Tx) -> None:
        db = service.Db(OWNER, tx)
        await repo.lock_recipe_for_edit(tx, HOUSEHOLD_ID, rid)
        line = _eggs_line(kitchen, rid)
        await service.update_recipe_ingredient(
            db, HOUSEHOLD_ID, rid, line, amount=8, unit=None, note=None
        )
        await service.resnapshot_recipe_meals(tx, HOUSEHOLD_ID, [rid])

    (logged,) = await _requests_while_held(
        kitchen,
        edit,
        (
            "POST",
            NUTRITION,
            {
                "meal_type": "dinner",
                "logged_at": plan_day(1),
                "items": [{"recipe_id": rid, "portions": 1}],
            },
        ),
    )
    assert logged.status_code == 201, logged.text
    assert _kcal(kitchen, OWNER_ID) == [310]


async def test_a_meal_naming_a_new_food_beside_a_recipe_racing_an_edit_making_that_food(
    kitchen: RealDb,
) -> None:
    """The food a named item creates commits before the recipe's share is taken: a
    recipe edit that holds the recipe and makes the same food by name then finds it
    instead of waiting on an uncommitted insert (a deadlock, answered 409)."""
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    outside = contextvars.copy_context()
    async with run(OWNER) as tx:
        await repo.lock_recipe_for_edit(tx, HOUSEHOLD_ID, rid)
        task = asyncio.create_task(
            call(
                kitchen,
                OWNER_ID,
                "POST",
                NUTRITION,
                {
                    "meal_type": "dinner",
                    "logged_at": plan_day(1),
                    "items": [
                        {"name": "Zucchetta"},
                        {"recipe_id": rid, "portions": 1},
                    ],
                },
            ),
            context=outside,
        )
        await _waiting_count(kitchen, 1)  # the meal waits on the recipe's share
        made = await foods_service.find_or_create_manual_food(
            FoodsStore(tx), HOUSEHOLD_ID, "food", "Zucchetta"
        )
    logged = await asyncio.wait_for(task, 30)
    assert logged.status_code == 201, logged.text
    assert (
        kitchen.scalar(
            "select count(*) from public.foods where normalized_name = 'zucchetta'"
        )
        == 1
    )
    assert (
        kitchen.scalar(
            "select count(*) from public.meal_items where food_id = %s", (made.id,)
        )
        == 1
    )


async def test_a_meal_of_two_recipes_takes_their_shares_in_id_order(
    kitchen: RealDb,
) -> None:
    """A Saved bulk delete locks recipes by id. A meal that lists the higher id
    first still takes its shares lowest id first, so the two never wait on each
    other (the meal answers 201, the delete's second lock is granted)."""
    _seed(kitchen)
    first = (await omelette(kitchen))["id"]
    scramble = await call(
        kitchen, OWNER_ID, "POST", "/recipes", {"name": "Scramble", "yield_portions": 1}
    )
    assert scramble.status_code == 201, scramble.text
    second = scramble.json()["id"]
    added = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"/recipes/{second}/ingredients",
        {"food_id": EGGS, "amount": 2, "unit": "each"},
    )
    assert added.status_code == 201, added.text
    low, high = sorted([first, second])
    outside = contextvars.copy_context()
    delete_error: BaseException | None = None
    async with run(OWNER) as tx:
        await tx.execute(
            "select id from public.recipes where id = %s for update", (low,)
        )
        task = asyncio.create_task(
            call(
                kitchen,
                OWNER_ID,
                "POST",
                NUTRITION,
                {
                    "meal_type": "dinner",
                    "logged_at": plan_day(1),
                    "items": [
                        {"recipe_id": high, "portions": 1},
                        {"recipe_id": low, "portions": 1},
                    ],
                },
            ),
            context=outside,
        )
        await _waiting_count(kitchen, 1)  # the meal waits on the lower id
        try:
            await tx.execute(
                "select id from public.recipes where id = %s for update", (high,)
            )
        except psycopg.errors.DeadlockDetected as err:
            delete_error = err
    logged = await asyncio.wait_for(task, 30)
    assert delete_error is None
    assert logged.status_code == 201, logged.text
    assert kitchen.scalar("select count(*) from public.meal_items") == 2


async def _meal_of_two_recipes_listed_high_first(real: RealDb) -> tuple[str, str, str]:
    """``(low, high, meal_id)``: a meal on the day before today whose stored items
    list the recipe with the higher id first."""
    _seed(real)
    first = (await omelette(real))["id"]
    scramble = await call(
        real, OWNER_ID, "POST", "/recipes", {"name": "Scramble", "yield_portions": 1}
    )
    assert scramble.status_code == 201, scramble.text
    second = scramble.json()["id"]
    added = await call(
        real,
        OWNER_ID,
        "POST",
        f"/recipes/{second}/ingredients",
        {"food_id": EGGS, "amount": 2, "unit": "each"},
    )
    assert added.status_code == 201, added.text
    low, high = sorted([first, second])
    made = await call(
        real,
        OWNER_ID,
        "POST",
        NUTRITION,
        {
            "meal_type": "dinner",
            "logged_at": plan_day(-1),
            "items": [
                {"recipe_id": high, "portions": 1},
                {"recipe_id": low, "portions": 1},
            ],
        },
    )
    assert made.status_code == 201, made.text
    return low, high, str(real.scalar("select id::text from public.meals"))


async def _answered_while_the_lower_recipe_is_held(
    real: RealDb, low: str, high: str, request: tuple[str, str, Any]
) -> httpx.Response:
    """A Saved-bulk-delete-shaped holder has the lower recipe ``for update`` and then
    asks for the higher one. The request must wait on the lower id holding nothing,
    so the holder's second lock is granted (no deadlock, no 409)."""
    outside = contextvars.copy_context()
    holder_error: BaseException | None = None
    method, path, body = request
    async with run(OWNER) as tx:
        await tx.execute(
            "select id from public.recipes where id = %s for update", (low,)
        )
        task = asyncio.create_task(
            call(real, OWNER_ID, method, path, body), context=outside
        )
        await _waiting_count(real, 1)  # the request waits on the lower id
        try:
            await tx.execute(
                "select id from public.recipes where id = %s for update", (high,)
            )
        except psycopg.errors.DeadlockDetected as err:
            holder_error = err
    answered = await asyncio.wait_for(task, 30)
    assert holder_error is None
    return answered


async def test_log_again_of_a_two_recipe_meal_takes_the_shares_in_id_order(
    kitchen: RealDb,
) -> None:
    low, high, meal_id = await _meal_of_two_recipes_listed_high_first(kitchen)
    logged = await _answered_while_the_lower_recipe_is_held(
        kitchen,
        low,
        high,
        ("POST", f"{NUTRITION}/{meal_id}/again", {"submit_key": "k1"}),
    )
    assert logged.status_code == 201, logged.text
    assert kitchen.scalar("select count(*) from public.meal_items") == 4


async def test_the_edit_sheet_of_a_two_recipe_meal_takes_the_shares_in_id_order(
    kitchen: RealDb,
) -> None:
    low, high, meal_id = await _meal_of_two_recipes_listed_high_first(kitchen)
    ids = [
        str(i)
        for (i,) in kitchen.rows(
            "select id::text from public.meal_items order by sort_order"
        )
    ]
    saved = await _answered_while_the_lower_recipe_is_held(
        kitchen,
        low,
        high,
        (
            "POST",
            f"{NUTRITION}/{meal_id}/sheet-edit",
            {
                "meal_type": "dinner",
                "logged_time": "12:00",
                "item_amounts": {ids[0]: 2, ids[1]: 2},
            },
        ),
    )
    assert saved.status_code == 200, saved.text
    assert sorted(
        float(p) for (p,) in kitchen.rows("select portions from public.meal_items")
    ) == [2, 2]


async def test_a_failing_resnapshot_refuses_the_whole_recipe_edit(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inside a recipe edit the re-snapshot shares its transaction: when it fails
    the edit rolls back and the person sees it refused."""
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    await _eat(kitchen, OWNER_ID, rid, plan_day(1))

    async def fails(*_a: Any, **_k: Any) -> int:
        raise RuntimeError("could not re-snapshot")

    monkeypatch.setattr(service, "resnapshot_recipe_meals", fails)
    res = await call(
        kitchen,
        OWNER_ID,
        "PATCH",
        f"/recipes/{rid}/ingredients/{_eggs_line(kitchen, rid)}",
        {"amount": 8},
    )
    assert res.status_code == 500, res.text
    assert (
        kitchen.scalar(
            "select amount::float8 from public.recipe_ingredients where food_id = %s",
            (EGGS,),
        )
        == 4
    )
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL]


async def test_a_failing_resnapshot_after_a_version_write_keeps_the_write(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """After a write that has committed (a version, a food) the error is logged and
    the write stays; the next write touching the recipe runs it again."""
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    await _eat(kitchen, MEMBER_ID, rid, plan_day(1))
    real = service.resnapshot_recipe_meals
    calls: list[str] = []

    async def fails(*_a: Any, **_k: Any) -> int:
        calls.append("failed")
        raise RuntimeError("could not re-snapshot")

    monkeypatch.setattr(service, "resnapshot_recipe_meals", fails)
    lines = (await call(kitchen, MEMBER_ID, "GET", f"/recipes/{rid}")).json()["lines"]
    eggs = next(x for x in lines if x["display_name"] == "Eggs")
    res = await call(
        kitchen,
        MEMBER_ID,
        "POST",
        f"/recipes/{rid}/variants/me/changes",
        {"action": "amount", "ingredient_id": eggs["id"], "amount": 6, "unit": "each"},
    )
    assert res.status_code == 201, res.text
    assert calls == ["failed"]
    assert "re-snapshot of recipe" in caplog.text
    assert _kcal(kitchen, MEMBER_ID) == [BASE_PORTION_KCAL]
    # The next write touching the recipe runs it again and brings the meal up.
    monkeypatch.setattr(service, "resnapshot_recipe_meals", real)
    await _set_eggs(kitchen, rid, 4)
    assert _kcal(kitchen, MEMBER_ID) == [MEMBER_PORTION_KCAL]
    assert (await call(kitchen, OWNER_ID, "GET", f"/recipes/{rid}")).status_code == 200


async def test_a_future_meal_of_a_recipe_taken_out_or_drafted_is_left_alone(
    kitchen: RealDb,
) -> None:
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    await _eat(kitchen, OWNER_ID, rid, plan_day(1))
    gone = await call(kitchen, OWNER_ID, "DELETE", f"/recipes/{rid}")
    assert gone.status_code == 204, gone.text
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL]
    assert kitchen.scalar("select count(*) from public.meal_items") == 1


# A food written through the foods domain (its nutrition, its usual product, a merge)
# reaches the recipes that use it: their meals dated today or later follow, in their
# own transactions after the food write has committed.

FOODS = "/api/v1/foods"
FARM_EGGS_KCAL = 200 + 30  # two eggs at 200 per 100 g, and the omelette's milk


async def _farm_eggs(real: RealDb) -> str:
    """A product under Eggs with its own nutrition (200 per 100 g): the first one
    is made the usual, which every recipe line on Eggs reads through."""
    added = await call(
        real,
        OWNER_ID,
        "POST",
        f"{FOODS}/foods/{EGGS}/products",
        {
            "new_product": {
                "name": "Farm eggs",
                "calories": 200,
                "protein_g": 12,
                "carbs_g": 1,
                "fat_g": 14,
            }
        },
    )
    assert added.status_code == 201, added.text
    assert added.json()["made_usual"] is True
    return str(added.json()["product_id"])


async def test_a_food_only_one_persons_version_uses_updates_that_persons_future_meal(
    kitchen: RealDb,
) -> None:
    _seed(kitchen)
    kitchen.execute(
        "update public.foods set calories = 100, protein_g = 10, carbs_g = 70, "
        "fat_g = 1 where id = %s",
        (FLOUR,),
    )
    rid = (await omelette(kitchen))["id"]
    added = await call(
        kitchen,
        MEMBER_ID,
        "POST",
        f"/recipes/{rid}/variants/me/changes",
        {"action": "add", "food_id": FLOUR, "amount": 50, "unit": "g"},
    )
    assert added.status_code == 201, added.text
    await _eat(kitchen, MEMBER_ID, rid, plan_day(-1))
    await _eat(kitchen, MEMBER_ID, rid, plan_day(1))
    await _eat(kitchen, OWNER_ID, rid, plan_day(1))
    # Flour is only in the member's version: 25 g a portion at 100 per 100 g.
    assert _kcal(kitchen, MEMBER_ID) == [BASE_PORTION_KCAL + 25] * 2
    changed = await call(
        kitchen, OWNER_ID, "PATCH", f"{FOODS}/foods/{FLOUR}", {"calories": 500}
    )
    assert changed.status_code == 200, changed.text
    # Their meal of tomorrow follows (25 g at 500 per 100 g); yesterday's stays and
    # so does the owner's, whose recipe never held flour.
    assert _kcal(kitchen, MEMBER_ID) == [
        BASE_PORTION_KCAL + 25,
        BASE_PORTION_KCAL + 125,
    ]
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL]


async def test_a_rename_of_a_food_leaves_the_meals_of_its_recipes_alone(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    await _eat(kitchen, OWNER_ID, rid, plan_day(1))
    seen: list[Any] = []

    async def noted(*args: Any, **_k: Any) -> None:
        seen.append(args)

    monkeypatch.setattr(service, "resnapshot_for_foods", noted)
    renamed = await call(
        kitchen, OWNER_ID, "PATCH", f"{FOODS}/foods/{EGGS}", {"name": "Hen eggs"}
    )
    assert renamed.status_code == 200, renamed.text
    assert seen == []


async def test_unfiling_the_usual_product_updates_a_future_recipe_meal(
    kitchen: RealDb,
) -> None:
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    await _eat(kitchen, OWNER_ID, rid, plan_day(-1))
    await _eat(kitchen, OWNER_ID, rid, plan_day(1))
    await _farm_eggs(kitchen)
    # Making it the usual moved the meal of tomorrow, not yesterday's.
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL, FARM_EGGS_KCAL]
    gone = await call(kitchen, OWNER_ID, "DELETE", f"{FOODS}/usuals/{EGGS}")
    assert gone.status_code == 204, gone.text
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL, BASE_PORTION_KCAL]


async def test_changing_or_taking_off_the_usual_product_moves_the_meals_with_it(
    kitchen: RealDb,
) -> None:
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    await _eat(kitchen, OWNER_ID, rid, plan_day(1))
    farm = await _farm_eggs(kitchen)
    assert _kcal(kitchen, OWNER_ID) == [FARM_EGGS_KCAL]
    cleared = await call(
        kitchen,
        OWNER_ID,
        "PUT",
        f"{FOODS}/foods/{EGGS}/usual-product",
        {"product_id": None},
    )
    assert cleared.status_code == 200, cleared.text
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL]
    again = await call(
        kitchen,
        OWNER_ID,
        "PUT",
        f"{FOODS}/foods/{EGGS}/usual-product",
        {"product_id": farm},
    )
    assert again.status_code == 200, again.text
    assert _kcal(kitchen, OWNER_ID) == [FARM_EGGS_KCAL]
    off = await call(
        kitchen, OWNER_ID, "DELETE", f"{FOODS}/foods/{EGGS}/products/{farm}"
    )
    assert off.status_code == 204, off.text
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL]


def _usual_from_product(farm: str) -> dict[str, Any]:
    return {"from_product": {"product_id": farm, "food_id": FLOUR}}


def _product_under_flour(farm: str) -> dict[str, Any]:
    return {"product_id": farm}


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (f"{FOODS}/usuals", _usual_from_product),
        (f"{FOODS}/foods/{FLOUR}/products", _product_under_flour),
    ],
    ids=["a usual from the product", "a product picked under the food"],
)
async def test_filing_a_usual_product_under_another_food_moves_the_old_foods_recipes(
    kitchen: RealDb, path: str, body: Callable[[str], dict[str, Any]]
) -> None:
    """Filing Eggs' usual product under Flour clears Eggs' usual link: a recipe line
    on Eggs reads Eggs' own numbers again, so its meal of tomorrow follows, though
    Eggs is not named by the request."""
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    await _eat(kitchen, OWNER_ID, rid, plan_day(1))
    farm = await _farm_eggs(kitchen)
    assert _kcal(kitchen, OWNER_ID) == [FARM_EGGS_KCAL]
    filed = await call(kitchen, OWNER_ID, "POST", path, body(farm))
    assert filed.status_code == 201, filed.text
    assert (
        kitchen.scalar(
            "select usual_product_id from public.foods where id = %s", (EGGS,)
        )
        is None
    )
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL]


async def test_a_merge_of_a_food_moves_the_meals_of_the_recipes_that_used_it(
    kitchen: RealDb,
) -> None:
    _seed(kitchen)
    dup = "00000000-0000-4000-8000-0a0000000a01"
    kitchen.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, grams_per_each, calories, protein_g, carbs_g, fat_g) values "
        "(%s, %s, 'food', 'Large eggs', 'large eggs', 'each', 50, 200, 12, 1, 10)",
        (dup, HOUSEHOLD_ID),
    )
    made = await call(
        kitchen, OWNER_ID, "POST", "/recipes", {"name": "Scramble", "yield_portions": 2}
    )
    rid = made.json()["id"]
    line = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"/recipes/{rid}/ingredients",
        {"food_id": dup, "amount": 4, "unit": "each"},
    )
    assert line.status_code == 201, line.text
    await _eat(kitchen, OWNER_ID, rid, plan_day(1))
    assert _kcal(kitchen, OWNER_ID) == [200]
    merged = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"{FOODS}/merges",
        {"keep_id": EGGS, "drop_id": dup},
    )
    assert merged.status_code == 200, merged.text
    # The recipe's line is on Eggs now (140 per 100 g): two eggs, 100 g.
    assert _kcal(kitchen, OWNER_ID) == [140]


OFF_COLA = "5449000000996"  # the Open Food Facts fixture: 42 kcal per 100 g
COLA_FOOD = "00000000-0000-4000-8000-0600000000d1"


async def _cola_float(real: RealDb, *, barcode_filed: bool) -> str:
    """A recipe of 100 g of a food Open Food Facts made but never filled (no
    nutrition yet), with tomorrow's and yesterday's meal of it logged. The food is
    filed under the barcode, or only knows it as its Open Food Facts id (what a
    scan of a usual finds)."""
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, nutrition_source, off_source_id) values "
        "(%s, %s, 'food', 'Cola', 'cola', 'g', 'openfoodfacts', %s)",
        (COLA_FOOD, HOUSEHOLD_ID, OFF_COLA),
    )
    if barcode_filed:
        real.execute(
            "insert into public.food_barcodes (household_id, barcode, food_id) "
            "values (%s, %s, %s)",
            (HOUSEHOLD_ID, OFF_COLA, COLA_FOOD),
        )
    made = await call(
        real, OWNER_ID, "POST", "/recipes", {"name": "Cola float", "yield_portions": 1}
    )
    assert made.status_code == 201, made.text
    rid = made.json()["id"]
    line = await call(
        real,
        OWNER_ID,
        "POST",
        f"/recipes/{rid}/ingredients",
        {"food_id": COLA_FOOD, "amount": 100, "unit": "g"},
    )
    assert line.status_code == 201, line.text
    await _eat(real, OWNER_ID, rid, plan_day(-1))
    await _eat(real, OWNER_ID, rid, plan_day(1))
    return rid


def _cola_kcal(real: RealDb) -> list[Any]:
    """Yesterday's and tomorrow's meal: null while the food has no nutrition."""
    return [
        k
        for (k,) in real.rows(
            "select calories::float8 from public.meals where user_id = %s "
            "order by logged_at",
            (OWNER_ID,),
        )
    ]


async def test_filling_a_food_from_a_barcode_resolution_updates_a_future_recipe_meal(
    kitchen: RealDb,
) -> None:
    await _cola_float(kitchen, barcode_filed=True)
    assert _cola_kcal(kitchen) == [None, None]
    done = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"{FOODS}/barcode-resolutions",
        {"barcode": OFF_COLA},
    )
    assert done.status_code == 200, done.text
    assert done.json()["food_id"] == COLA_FOOD
    # Open Food Facts filled the nutrition (42 kcal per 100 g): tomorrow's meal
    # follows, yesterday's stays as it was logged.
    assert _cola_kcal(kitchen) == [None, 42]


async def test_filling_a_food_from_a_usual_scan_updates_a_future_recipe_meal(
    kitchen: RealDb,
) -> None:
    await _cola_float(kitchen, barcode_filed=False)
    assert _cola_kcal(kitchen) == [None, None]
    scan = await call(
        kitchen, OWNER_ID, "POST", f"{FOODS}/scans", {"barcode": OFF_COLA}
    )
    assert scan.status_code == 200, scan.text
    assert (scan.json()["kind"], scan.json()["product_id"]) == ("found", COLA_FOOD)
    assert _cola_kcal(kitchen) == [None, 42]


async def test_filling_a_food_from_a_barcode_open_updates_a_future_recipe_meal(
    kitchen: RealDb,
) -> None:
    await _cola_float(kitchen, barcode_filed=True)
    assert _cola_kcal(kitchen) == [None, None]
    opened = await call(
        kitchen, OWNER_ID, "POST", f"{FOODS}/barcode-opens", {"barcode": OFF_COLA}
    )
    assert opened.status_code == 200, opened.text
    assert (opened.json()["outcome"], opened.json()["food_id"]) == ("food", COLA_FOOD)
    assert _cola_kcal(kitchen) == [None, 42]


async def test_filling_a_food_from_a_fridge_barcode_add_updates_a_future_recipe_meal(
    kitchen: RealDb,
) -> None:
    await _cola_float(kitchen, barcode_filed=False)
    assert _cola_kcal(kitchen) == [None, None]
    added = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/api/v1/kitchen/fridge-items",
        {"location_id": FRIDGE, "amount": 330, "unit": "g", "barcode": OFF_COLA},
    )
    assert added.status_code == 201, added.text
    assert _cola_kcal(kitchen) == [None, 42]


async def test_filling_a_food_from_a_grocery_barcode_add_updates_a_future_recipe_meal(
    kitchen: RealDb,
) -> None:
    await _cola_float(kitchen, barcode_filed=True)
    assert _cola_kcal(kitchen) == [None, None]
    added = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/api/v1/kitchen/grocery-lines",
        {"barcode": OFF_COLA, "store_id": STORE, "amount": 330, "unit": "g"},
    )
    assert added.status_code == 201, added.text
    assert _cola_kcal(kitchen) == [None, 42]


async def test_a_failing_resnapshot_after_a_food_write_keeps_the_food_write(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The food write has committed before the meals follow it: a failure there is
    logged, the write stays and the person sees it done; the next write touching the
    recipe brings the meal up."""
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    await _eat(kitchen, OWNER_ID, rid, plan_day(1))
    real = service.resnapshot_recipe_meals

    async def fails(*_a: Any, **_k: Any) -> int:
        raise RuntimeError("could not re-snapshot")

    monkeypatch.setattr(service, "resnapshot_recipe_meals", fails)
    changed = await call(
        kitchen, OWNER_ID, "PATCH", f"{FOODS}/foods/{EGGS}", {"calories": 200}
    )
    assert changed.status_code == 200, changed.text
    assert (
        kitchen.scalar(
            "select calories::float8 from public.foods where id = %s", (EGGS,)
        )
        == 200
    )
    assert "re-snapshot of recipe" in caplog.text
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL]
    monkeypatch.setattr(service, "resnapshot_recipe_meals", real)
    await _set_eggs(kitchen, rid, 4.0001)
    assert _kcal(kitchen, OWNER_ID) == [FARM_EGGS_KCAL]


async def test_a_food_write_that_cannot_find_its_recipes_still_stands(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    await _eat(kitchen, OWNER_ID, rid, plan_day(1))

    async def fails(*_a: Any, **_k: Any) -> list[str]:
        raise RuntimeError("could not list")

    monkeypatch.setattr(service, "recipes_using_foods", fails)
    changed = await call(
        kitchen, OWNER_ID, "PATCH", f"{FOODS}/foods/{EGGS}", {"calories": 200}
    )
    assert changed.status_code == 200, changed.text
    assert "could not find the recipes using foods" in caplog.text
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL]


async def _archive_the_usual_product(
    kitchen: RealDb, how: str, farm: str, other_recipe: str | None
) -> None:
    if how == "patch":
        done = await call(
            kitchen, OWNER_ID, "PATCH", f"{FOODS}/foods/{farm}", {"archived": True}
        )
        assert done.status_code == 200, done.text
        return
    body: dict[str, Any] = {"food_ids": [farm]}
    if how == "saved-with-recipes":
        body["recipe_ids"] = [other_recipe]
    done = await call(kitchen, OWNER_ID, "POST", f"{FOODS}/saved-archives", body)
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "applied"


@pytest.mark.parametrize("how", ["patch", "saved", "saved-with-recipes"])
async def test_archiving_the_usual_product_updates_a_future_recipe_meal(
    kitchen: RealDb, how: str
) -> None:
    """Archiving a usual product unfiles it from its plain food: the recipe that read
    through it makes the plain food's own figures again, so tomorrow's meal of it
    moves back and yesterday's stays, whichever way the product is archived (the
    food's own edit, Saved's bulk delete, or the bulk delete that also deletes a
    recipe)."""
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    scramble = (
        await call(
            kitchen,
            OWNER_ID,
            "POST",
            "/recipes",
            {"name": "Scramble", "yield_portions": 1},
        )
    ).json()["id"]
    await _eat(kitchen, OWNER_ID, rid, plan_day(-1))
    await _eat(kitchen, OWNER_ID, rid, plan_day(1))
    farm = await _farm_eggs(kitchen)
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL, FARM_EGGS_KCAL]
    await _archive_the_usual_product(kitchen, how, farm, scramble)
    assert (
        kitchen.scalar(
            "select archived_at is not null from public.foods where id = %s", (farm,)
        )
        is True
    )
    assert _kcal(kitchen, OWNER_ID) == [BASE_PORTION_KCAL, BASE_PORTION_KCAL]


# ----------------------------------------------------------------------
# Cook People
#
# The cook sheet's people: Ate it takes the stock and logs a meal for each of them
# now, in one transaction; Cooked it takes the stock and logs nothing.
# ----------------------------------------------------------------------


def _fridge(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select food_id::text, amount::float8 from public.fridge_items order by 1"
    )


async def _stocked(real: RealDb, eggs: float = 10) -> str:
    _seed(real)
    rid = (await omelette(real))["id"]
    await _stock(real, EGGS, eggs, "each")
    await _stock(real, MILK, 1000, "ml")
    return rid


async def _cook(real: RealDb, rid: str, person: str = OWNER_ID, **body: Any) -> Any:
    return await call(
        real,
        person,
        "POST",
        f"/recipes/{rid}/cook",
        {"total_portions": 2, "meal_type": "dinner", **body},
    )


async def test_ate_it_takes_the_stock_and_logs_each_person_their_own_meal(
    kitchen: RealDb,
) -> None:
    rid = await _stocked(kitchen)
    await _members_version(kitchen, rid)
    res = await _cook(
        kitchen,
        rid,
        ADMIN_ID,
        log_meals=True,
        people=[
            {"member_id": OWNER_ID, "portions": 1},
            {"member_id": MEMBER_ID, "portions": 1},
        ],
        submit_key="eat-1",
    )
    assert res.status_code == 200, res.text
    assert len(res.json()["meal_ids"]) == 2
    # The stock is the base's: 2 portions are 4 eggs and 100 ml. The meals are each
    # person's own: the owner's portion is 2 eggs and 50 ml, the member's 3 eggs.
    assert _fridge(kitchen) == [(EGGS, 6.0), (MILK, 900.0)]
    assert [(m[0], m[2]) for m in _meals(kitchen)] == [
        (OWNER_ID, BASE_PORTION_KCAL),
        (MEMBER_ID, MEMBER_PORTION_KCAL),
    ]
    assert kitchen.rows(
        "select idempotency_key from public.meals order by user_id"
    ) == [(f"eat-1:{OWNER_ID}:{today()}",), (f"eat-1:{MEMBER_ID}:{today()}",)]
    assert await ledger_holds() == []
    again = await _cook(
        kitchen,
        rid,
        ADMIN_ID,
        log_meals=True,
        people=[
            {"member_id": OWNER_ID, "portions": 1},
            {"member_id": MEMBER_ID, "portions": 1},
        ],
        submit_key="eat-1",
    )
    assert (again.json()["already_cooked"], again.json()["meal_ids"]) == (True, [])
    assert kitchen.scalar("select count(*) from public.meals") == 2
    assert _fridge(kitchen) == [(EGGS, 6.0), (MILK, 900.0)]


async def test_an_old_cook_form_posting_log_serving_logs_the_actor_one_serving(
    kitchen: RealDb,
) -> None:
    """A cook sheet loaded before a deploy still posts ``log_serving``: with neither
    ``people`` nor ``log_meals`` it is Ate it for the person cooking, one portion
    of their own version, as it was."""
    rid = await _stocked(kitchen)
    await _members_version(kitchen, rid)
    res = await _cook(kitchen, rid, MEMBER_ID, log_serving=True)
    assert res.status_code == 200, res.text
    assert len(res.json()["meal_ids"]) == 1
    assert [(m[0], m[2]) for m in _meals(kitchen)] == [(MEMBER_ID, MEMBER_PORTION_KCAL)]
    assert _fridge(kitchen) == [(EGGS, 6.0), (MILK, 900.0)]


async def test_log_serving_gives_way_to_people_and_to_log_meals_when_they_are_sent(
    kitchen: RealDb,
) -> None:
    rid = await _stocked(kitchen, eggs=20)
    # On its own the old flag is Ate it for the person cooking: the contrast.
    alone = await _cook(kitchen, rid, MEMBER_ID, log_serving=True)
    assert alone.status_code == 200, alone.text
    assert [m[0] for m in _meals(kitchen)] == [MEMBER_ID]
    named = await _cook(
        kitchen,
        rid,
        MEMBER_ID,
        log_serving=True,
        log_meals=True,
        people=[{"member_id": OWNER_ID, "portions": 1}],
    )
    assert named.status_code == 200, named.text
    assert sorted(m[0] for m in _meals(kitchen)) == sorted([MEMBER_ID, OWNER_ID])
    cooked_it = await _cook(kitchen, rid, MEMBER_ID, log_serving=True, log_meals=False)
    assert cooked_it.status_code == 200, cooked_it.text
    assert cooked_it.json()["meal_ids"] == []
    assert sorted(m[0] for m in _meals(kitchen)) == sorted([MEMBER_ID, OWNER_ID])


async def test_cooked_it_takes_the_stock_and_logs_nothing(kitchen: RealDb) -> None:
    rid = await _stocked(kitchen)
    res = await _cook(
        kitchen,
        rid,
        log_meals=False,
        people=[{"member_id": OWNER_ID, "portions": 2}],
    )
    assert res.status_code == 200, res.text
    assert res.json()["meal_ids"] == []
    assert kitchen.scalar("select count(*) from public.meals") == 0
    assert _fridge(kitchen) == [(EGGS, 6.0), (MILK, 900.0)]


def _cook_rows_meal_ids(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select distinct meal_id::text from public.stock_movements "
        "where reason = 'cook'"
    )


async def test_cooked_it_on_a_logged_meal_stamps_that_meal_on_every_cook_row(
    kitchen: RealDb,
) -> None:
    rid = await _stocked(kitchen)
    [meal] = (await _log(kitchen, rid)).json()["meal_ids"]
    res = await _cook(kitchen, rid, log_meals=False, meal_id=meal)
    assert res.status_code == 200, res.text
    assert _fridge(kitchen) == [(EGGS, 6.0), (MILK, 900.0)]
    assert _cook_rows_meal_ids(kitchen) == [(meal,)]


async def test_ate_it_names_no_meal_on_its_cook_rows(
    kitchen: RealDb,
) -> None:
    rid = await _stocked(kitchen)
    res = await _cook(
        kitchen,
        rid,
        log_meals=True,
        people=[
            {"member_id": OWNER_ID, "portions": 1},
            {"member_id": MEMBER_ID, "portions": 1},
        ],
    )
    assert res.status_code == 200, res.text
    assert len(res.json()["meal_ids"]) == 2
    assert _cook_rows_meal_ids(kitchen) == [(None,)]


async def test_a_cook_refuses_a_meal_that_is_not_this_recipes_and_takes_nothing(
    kitchen: RealDb,
) -> None:
    rid = await _stocked(kitchen)
    toast = await call(
        kitchen, OWNER_ID, "POST", "/recipes", {"name": "Toast", "yield_portions": 1}
    )
    assert toast.status_code == 201, toast.text
    added = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"/recipes/{toast.json()['id']}/ingredients",
        {"food_id": MILK, "amount": 100, "unit": "ml"},
    )
    assert added.status_code == 201, added.text
    [toast_meal] = (await _log(kitchen, toast.json()["id"])).json()["meal_ids"]
    [omelette_meal] = (await _log(kitchen, rid)).json()["meal_ids"]
    refused = await _cook(kitchen, rid, log_meals=False, meal_id=toast_meal)
    assert (refused.status_code, refused.json()["code"]) == (422, "invalid_input")
    # Ate it logs its own meals: naming one as well is refused too.
    both = await _cook(
        kitchen,
        rid,
        log_meals=True,
        people=[{"member_id": OWNER_ID, "portions": 1}],
        meal_id=omelette_meal,
    )
    assert (both.status_code, both.json()["code"]) == (422, "invalid_input")
    malformed = await _cook(kitchen, rid, log_meals=False, meal_id="tomorrow")
    assert malformed.status_code == 422, malformed.text
    assert _fridge(kitchen) == [(EGGS, 10.0), (MILK, 1000.0)]
    assert _cook_rows_meal_ids(kitchen) == []


async def test_cooked_it_does_not_check_the_people_it_does_not_log(
    kitchen: RealDb,
) -> None:
    # The sheet posts the ticked people at their saved portions, which may be over
    # the log limit; Cooked it logs nobody, so it only moves the stock.
    rid = await _stocked(kitchen)
    saved = await call(
        kitchen, OWNER_ID, "PUT", f"/recipes/{rid}/portions/me", {"portion_count": 1000}
    )
    assert saved.status_code == 200, saved.text
    res = await _cook(
        kitchen,
        rid,
        log_meals=False,
        people=[{"member_id": OWNER_ID, "portions": 1000}],
    )
    assert res.status_code == 200, res.text
    assert res.json()["meal_ids"] == []
    assert _fridge(kitchen) == [(EGGS, 6.0), (MILK, 900.0)]


_COOK_REFUSED: list[tuple[str, dict[str, Any], int, str]] = [
    ("no people", {"people": []}, 422, "Pick at least one person"),
    (
        "an outsider",
        {"people": [{"member_id": OTHER_OWNER_ID, "portions": 1}]},
        403,
        "Pick people who are in the household.",
    ),
    (
        "a repeated person",
        {
            "people": [
                {"member_id": OWNER_ID, "portions": 1},
                {"member_id": OWNER_ID, "portions": 1},
            ]
        },
        422,
        "List each person once",
    ),
    (
        "zero portions",
        {"people": [{"member_id": OWNER_ID, "portions": 0}]},
        422,
        "portions greater than zero",
    ),
    (
        "portions over 999",
        {"people": [{"member_id": OWNER_ID, "portions": 1000}]},
        422,
        "999 portions",
    ),
]


@pytest.mark.parametrize(
    ("what", "body", "status", "detail"),
    _COOK_REFUSED,
    ids=[r[0] for r in _COOK_REFUSED],
)
async def test_ate_it_is_refused_before_any_stock_moves(
    kitchen: RealDb, what: str, body: dict[str, Any], status: int, detail: str
) -> None:
    rid = await _stocked(kitchen)
    res = await _cook(kitchen, rid, log_meals=True, **body)
    assert res.status_code == status, (what, res.text)
    assert detail in res.json()["detail"]
    assert _fridge(kitchen) == [(EGGS, 10.0), (MILK, 1000.0)]
    assert kitchen.scalar("select count(*) from public.meals") == 0
    assert kitchen.scalar("select count(*) from public.stock_movements") == 2


async def test_a_shortfall_shows_as_it_does_and_the_meals_are_still_logged(
    kitchen: RealDb,
) -> None:
    rid = await _stocked(kitchen, eggs=1)
    res = await _cook(
        kitchen,
        rid,
        log_meals=True,
        people=[{"member_id": OWNER_ID, "portions": 2}],
    )
    assert res.status_code == 200, res.text
    assert [(s["display_name"], s["amount"]) for s in res.json()["shortfalls"]] == [
        ("Eggs", 3)
    ]
    assert len(res.json()["meal_ids"]) == 1
    assert kitchen.scalar("select count(*) from public.meals") == 1
    assert await ledger_holds() == []


async def test_a_draft_recipe_is_refused_and_nothing_moves(kitchen: RealDb) -> None:
    rid = await _stocked(kitchen)
    kitchen.execute(
        "update public.recipes set verification = 'unverified', "
        "draft_expires_at = now() + interval '3 days' where id = %s",
        (rid,),
    )
    res = await _cook(
        kitchen,
        rid,
        log_meals=True,
        people=[{"member_id": OWNER_ID, "portions": 1}],
    )
    assert res.status_code >= 400, res.text
    assert kitchen.scalar("select count(*) from public.meals") == 0
    assert _fridge(kitchen) == [(EGGS, 10.0), (MILK, 1000.0)]


async def test_the_people_do_not_change_what_the_cook_takes(
    kitchen: RealDb,
) -> None:
    """The stock is the version the sheet previewed (the base unless one is named),
    whoever is ticked: the people are only who the meals are for."""
    rid = await _stocked(kitchen)
    await _members_version(kitchen, rid)
    res = await _cook(
        kitchen,
        rid,
        log_meals=False,
        people=[{"member_id": MEMBER_ID, "portions": 2}],
    )
    assert res.status_code == 200, res.text
    assert _fridge(kitchen) == [(EGGS, 6.0), (MILK, 900.0)]
    named = await _cook(
        kitchen,
        rid,
        log_meals=False,
        version=MEMBER_ID,
        people=[{"member_id": OWNER_ID, "portions": 1}],
        submit_key="named",
    )
    assert named.status_code == 200, named.text
    # The member's version is 3 eggs a portion: the 6 left are all 2 portions take.
    assert _fridge(kitchen) == [(MILK, 800.0)]


# ----------------------------------------------------------------------
# Eaten
#
# Who has a recipe in a meal today and on one other day: the cook sheet's people
# (``GET /api/v1/recipes/recipes/{id}/eaten`` and the recipe page's ``eaten``).
# ----------------------------------------------------------------------


async def _eaten(real: RealDb, rid: str, query: str = "") -> Any:
    res = await call(real, OWNER_ID, "GET", f"/recipes/{rid}/eaten{query}")
    assert res.status_code == 200, res.text
    return res.json()


async def test_the_eaten_read_names_who_has_the_recipe_today_and_on_the_day_asked(
    kitchen: RealDb,
) -> None:
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    both = [
        {"member_id": OWNER_ID, "portions": 2},
        {"member_id": MEMBER_ID, "portions": 1},
    ]
    assert (await _log(kitchen, rid, date=today(), people=both)).status_code == 201
    assert (
        await _log(kitchen, rid, date=plan_day(1), people=both[:1])
    ).status_code == 201
    only_today = await _eaten(kitchen, rid)
    assert only_today["today"] == today()
    assert sorted(
        (m["user_id"], m["day"], m["portions"]) for m in only_today["meals"]
    ) == [
        (OWNER_ID, today(), 2),
        (MEMBER_ID, today(), 1),
    ]
    both_days = await _eaten(kitchen, rid, f"?date={plan_day(1)}")
    assert sorted((m["user_id"], m["day"]) for m in both_days["meals"]) == [
        (OWNER_ID, today()),
        (OWNER_ID, plan_day(1)),
        (MEMBER_ID, today()),
    ]
    # The day asked for may be today: its meals come once.
    again = await _eaten(kitchen, rid, f"?date={today()}")
    assert len(again["meals"]) == 2


async def test_the_eaten_read_leaves_out_other_recipes_and_refuses_a_bad_day(
    kitchen: RealDb,
) -> None:
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    assert (await _log(kitchen, rid, date=today())).status_code == 201
    other = (
        await call(
            kitchen,
            OWNER_ID,
            "POST",
            "/recipes",
            {"name": "Toast", "yield_portions": 1},
        )
    ).json()["id"]
    assert (await _eaten(kitchen, other))["meals"] == []
    bad = await call(kitchen, OWNER_ID, "GET", f"/recipes/{rid}/eaten?date=tomorrow")
    assert bad.status_code == 422, bad.text
    gone = await call(
        kitchen,
        OWNER_ID,
        "GET",
        "/recipes/00000000-0000-4000-8000-0000000000ff/eaten",
    )
    assert gone.status_code == 404, gone.text


async def test_the_recipe_page_carries_who_has_the_recipe_today(
    kitchen: RealDb,
) -> None:
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    assert (await _log(kitchen, rid, date=today())).status_code == 201
    assert (await _log(kitchen, rid, date=plan_day(1))).status_code == 201
    page = await call(
        kitchen, OWNER_ID, "GET", f"/api/v1/views/recipe-pages/recipes/{rid}"
    )
    assert page.status_code == 200, page.text
    eaten = page.json()["page"]["eaten"]
    assert eaten["today"] == today()
    assert [(m["user_id"], m["day"]) for m in eaten["meals"]] == [(OWNER_ID, today())]
    gone = await call(
        kitchen,
        OWNER_ID,
        "GET",
        "/api/v1/views/recipe-pages/recipes/00000000-0000-4000-8000-0000000000ff",
    )
    assert gone.json()["page"]["eaten"]["meals"] == []


# ----------------------------------------------------------------------
# Missing
#
# What the recipe meals in a range still need beyond the fridge:
# ``upcoming_recipe_needs``, ``GET /api/v1/recipes/missing-foods`` and
# ``POST /api/v1/recipes/missing-foods/grocery``.
# ----------------------------------------------------------------------


async def _missing(
    real: RealDb, start: str, end: str, person: str = OWNER_ID
) -> dict[str, dict[str, Any]]:
    res = await call(real, person, "GET", f"/missing-foods?from={start}&to={end}")
    assert res.status_code == 200, res.text
    return {x["display_name"]: x for x in res.json()["missing"]}


async def test_the_missing_of_meals_sums_portions_per_recipe_day_and_version(
    kitchen: RealDb,
) -> None:
    rid = (await omelette(kitchen))["id"]
    await _members_version(kitchen, rid)  # the member eats 3 eggs a portion
    await _stock(kitchen, EGGS, 2, "each")
    both = [
        {"member_id": OWNER_ID, "portions": 1},
        {"member_id": MEMBER_ID, "portions": 1},
    ]
    assert (await _log(kitchen, rid, people=both)).status_code == 201
    got = await _missing(kitchen, plan_day(1), plan_day(1))
    # The owner's base portion is 2 eggs and 50 ml, the member's 3 eggs and 50 ml;
    # 2 eggs are in the fridge.
    assert got["Eggs"]["amount"] == 3
    assert got["Eggs"]["unit"] == "each"
    assert got["Milk"]["amount"] == 100
    assert [n["date"] for n in got["Eggs"]["needed_by"]] == [plan_day(1), plan_day(1)]
    assert {n["recipe_name"] for n in got["Eggs"]["needed_by"]} == {"Omelette"}
    # Outside the days the meals are on, nothing is missing.
    assert await _missing(kitchen, plan_day(2), plan_day(4)) == {}


async def test_what_a_missing_food_is_needed_by_names_the_meal_by_meal_id(
    kitchen: RealDb,
) -> None:
    """The new response names the meals by ``meal_id`` (not the plan's ``plan_id``)."""
    rid = (await omelette(kitchen))["id"]
    logged = await _log(
        kitchen,
        rid,
        people=[
            {"member_id": OWNER_ID, "portions": 1},
            {"member_id": MEMBER_ID, "portions": 1},
        ],
    )
    assert logged.status_code == 201, logged.text
    got = await _missing(kitchen, plan_day(1), plan_day(1))
    needed_by = got["Eggs"]["needed_by"]
    assert sorted(n["meal_id"] for n in needed_by) == sorted(logged.json()["meal_ids"])
    assert all("plan_id" not in n for n in needed_by)


async def test_a_range_over_several_days_adds_each_days_portions(
    kitchen: RealDb,
) -> None:
    rid = (await omelette(kitchen))["id"]
    res = await _log(kitchen, rid, through=plan_day(3))
    assert res.status_code == 201, res.text
    got = await _missing(kitchen, plan_day(1), plan_day(3))
    assert got["Eggs"]["amount"] == 6
    assert got["Milk"]["amount"] == 150


async def test_a_meal_whose_recipe_was_deleted_or_is_a_draft_is_skipped(
    kitchen: RealDb,
) -> None:
    gone = (await omelette(kitchen))["id"]
    draft = (await omelette(kitchen))["id"]
    await _eat(kitchen, OWNER_ID, gone, plan_day(1))
    await _eat(kitchen, OWNER_ID, draft, plan_day(1))
    assert len(await _missing(kitchen, plan_day(1), plan_day(1))) == 2
    assert (
        await call(kitchen, OWNER_ID, "DELETE", f"/recipes/{gone}")
    ).status_code == 204
    kitchen.execute(
        "update public.recipes set verification = 'unverified', "
        "draft_expires_at = now() + interval '3 days' where id = %s",
        (draft,),
    )
    assert await _missing(kitchen, plan_day(1), plan_day(1)) == {}
    async with run(OWNER) as tx:
        assert (
            await service.upcoming_recipe_needs(
                tx, HOUSEHOLD_ID, plan_day(1), plan_day(1)
            )
            == []
        )


async def test_the_upcoming_read_returns_only_recipe_fields_of_current_members(
    kitchen: RealDb,
) -> None:
    """A meal of free text, and the other foods of a meal with a recipe in it, never
    come back; neither does the meal of someone who left the household."""
    rid = (await omelette(kitchen))["id"]
    free = await call(
        kitchen,
        MEMBER_ID,
        "POST",
        "/api/v1/nutrition/meals",
        {
            "meal_type": "dinner",
            "description": "Secret midnight cake",
            "calories": 900,
            "logged_at": plan_day(1),
        },
    )
    assert free.status_code == 201, free.text
    await _eat(
        kitchen,
        MEMBER_ID,
        rid,
        plan_day(1),
        extra=[{"food_id": FLOUR, "amount": 80, "unit": "g"}],
    )
    async with run(OWNER) as tx:
        rows = await service.upcoming_recipe_needs(
            tx, HOUSEHOLD_ID, plan_day(1), plan_day(1)
        )
    assert [(r.owner_id, r.recipe_name, r.portions, r.day) for r in rows] == [
        (MEMBER_ID, "Omelette", 1, plan_day(1))
    ]
    assert not any("cake" in str(r).lower() or "flour" in str(r).lower() for r in rows)
    text = (
        await call(
            kitchen,
            OWNER_ID,
            "GET",
            f"/missing-foods?from={plan_day(1)}&to={plan_day(1)}",
        )
    ).text
    assert "cake" not in text.lower()
    assert "Flour" not in text


@pytest.mark.parametrize(
    "meal",
    [
        {"description": "Secret midnight cake", "calories": 900},
        {"items": [{"food_id": FLOUR, "amount": 80, "unit": "g"}]},
        {"items": [{"food_id": MILK, "amount": 200, "unit": "ml"}]},
        {
            "description": "Soup",
            "items": [{"food_id": FLOUR, "amount": 30, "unit": "g"}],
        },
    ],
    ids=["free text", "one food", "another food", "text with a food"],
)
async def test_a_meal_that_holds_no_recipe_never_reaches_the_missing_readers(
    kitchen: RealDb, meal: dict[str, Any]
) -> None:
    """Every form of a meal without a recipe item, eaten by another member on a
    day ahead, stays out of the recipe-meal read and the missing foods."""
    made = await call(
        kitchen,
        MEMBER_ID,
        "POST",
        "/api/v1/nutrition/meals",
        {"meal_type": "dinner", "logged_at": plan_day(1), **meal},
    )
    assert made.status_code == 201, made.text
    async with run(OWNER) as tx:
        assert (
            await service.upcoming_recipe_needs(
                tx, HOUSEHOLD_ID, plan_day(1), plan_day(1)
            )
            == []
        )
    assert await _missing(kitchen, plan_day(1), plan_day(1)) == {}


@pytest.mark.parametrize(
    ("query", "detail"),
    [
        ("from={a}&to={b}", "from must not be after to."),
        ("from=soon&to={a}", "from must be a date"),
        ("from={a}&to=2026-02-30", "to must be a date"),
        ("from=2026-01-01&to=2026-12-31", "within 62 days"),
        ("from=9999-12-31&to=9999-12-31", "to must be before 9999-12-31."),
    ],
)
async def test_a_missing_range_is_refused_when_it_does_not_make_sense(
    kitchen: RealDb, query: str, detail: str
) -> None:
    res = await call(
        kitchen,
        OWNER_ID,
        "GET",
        "/missing-foods?" + query.format(a=plan_day(1), b=plan_day(0)),
    )
    assert res.status_code == 422, res.text
    assert detail in res.json()["detail"]


async def test_the_missing_foods_of_meals_go_on_the_list_once(kitchen: RealDb) -> None:
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    assert (await _log(kitchen, rid, through=plan_day(2))).status_code == 201
    body = {"from": plan_day(1), "to": plan_day(2)}
    added = await call(kitchen, MEMBER_ID, "POST", "/missing-foods/grocery", body)
    assert added.status_code == 200, added.text
    assert added.json()["missing"] == 2
    assert sorted(a["display_name"] for a in added.json()["added"]) == ["Eggs", "Milk"]
    assert kitchen.rows(
        "select f.name, l.amount::float8, l.unit, l.source from public.grocery_lines l "
        "join public.foods f on f.id = l.food_id order by f.name"
    ) == [("Eggs", 4.0, "each", "plan"), ("Milk", 100.0, "ml", "plan")]
    again = await call(kitchen, MEMBER_ID, "POST", "/missing-foods/grocery", body)
    assert again.json()["added"] == []
    assert len(again.json()["on_list"]) == 2
    # What the list holds is already off the need: nothing is missing, and the list
    # is as it was.
    assert again.json()["missing"] == 0
    assert kitchen.rows(
        "select f.name, l.amount::float8 from public.grocery_lines l "
        "join public.foods f on f.id = l.food_id order by f.name"
    ) == [("Eggs", 4.0), ("Milk", 100.0)]


async def _missing_read(
    real: RealDb, query: str, person: str = OWNER_ID
) -> httpx.Response:
    return await call(real, person, "GET", f"/missing-foods?{query}")


async def _on_the_list(
    food_id: str, amount: float, unit: str, *, checked: bool = False
) -> None:
    added = await kitchen_service.add_line(
        OWNER,
        HOUSEHOLD_ID,
        kind="food",
        food_id=food_id,
        amount=amount,
        unit=unit,
        store_id=STORE,
    )
    if checked:
        async with run(OWNER) as tx:
            await tx.execute(
                "update public.grocery_lines set checked = true where id = %s",
                (added.line.id,),
            )


# What the missing read says beside ``missing`` and ``reason`` with no recipe named.
_NO_ROWS: dict[str, Any] = {"missing_count": None, "ingredients": []}


async def test_a_range_wholly_before_today_answers_empty_with_the_reason_past(
    kitchen: RealDb,
) -> None:
    """With meals in it or none, a range before today is a 200 that says why."""
    rid = (await omelette(kitchen))["id"]
    assert (await _log(kitchen, rid, date=plan_day(-3))).status_code == 201
    with_meal = await _missing_read(kitchen, f"from={plan_day(-3)}&to={plan_day(-1)}")
    assert (with_meal.status_code, with_meal.json()) == (
        200,
        {"missing": [], "reason": "past", **_NO_ROWS},
    )
    no_meal = await _missing_read(kitchen, f"from={plan_day(-30)}&to={plan_day(-20)}")
    assert (no_meal.status_code, no_meal.json()) == (
        200,
        {"missing": [], "reason": "past", **_NO_ROWS},
    )


async def test_only_meals_from_today_on_count_and_a_range_reaching_today_has_no_reason(
    kitchen: RealDb,
) -> None:
    """A range that starts in the past and reaches today leaves its past meals
    out; today's and tomorrow's count, and nothing about the range is "past"."""
    rid = (await omelette(kitchen))["id"]
    for day in (-1, 0, 1):
        assert (await _log(kitchen, rid, date=plan_day(day))).status_code == 201
    for first, last, dates in (
        (-1, 1, [plan_day(0), plan_day(1)]),
        (0, 0, [plan_day(0)]),
        (1, 1, [plan_day(1)]),
    ):
        res = await _missing_read(
            kitchen, f"from={plan_day(first)}&to={plan_day(last)}"
        )
        body = res.json()
        assert (res.status_code, body["reason"]) == (200, None)
        eggs = next(x for x in body["missing"] if x["display_name"] == "Eggs")
        assert eggs["amount"] == 2 * len(dates)
        assert [n["date"] for n in eggs["needed_by"]] == dates


async def test_a_meal_already_cooked_today_needs_nothing_but_tomorrow_s_still_does(
    kitchen: RealDb,
) -> None:
    """Cooked means what the stock ledger says; the meal after it is missing."""
    rid = (await omelette(kitchen))["id"]
    await _stock(kitchen, EGGS, 4, "each")
    await _stock(kitchen, MILK, 100, "ml")
    for day in (0, 1):
        assert (await _log(kitchen, rid, date=plan_day(day))).status_code == 201
    cooked = await call(
        kitchen, OWNER_ID, "POST", f"/recipes/{rid}/cook", {"total_portions": 2}
    )
    assert cooked.status_code == 200, cooked.text
    got = await _missing(kitchen, plan_day(0), plan_day(1))
    assert (got["Eggs"]["amount"], got["Milk"]["amount"]) == (2, 50)
    assert [n["date"] for n in got["Eggs"]["needed_by"]] == [plan_day(1)]


async def test_a_range_reaching_today_with_no_meals_is_not_past(
    kitchen: RealDb,
) -> None:
    """Nothing to buy and nothing wrong with the range: no reason."""
    await omelette(kitchen)
    for first, last in ((0, 3), (-2, 0), (2, 5)):
        res = await _missing_read(
            kitchen, f"from={plan_day(first)}&to={plan_day(last)}"
        )
        assert (res.status_code, res.json()) == (
            200,
            {"missing": [], "reason": None, **_NO_ROWS},
        )


@pytest.mark.parametrize(
    ("food", "amount", "unit", "checked", "expected"),
    [
        (EGGS, 2, "each", False, {"Milk": 50}),
        ("product", 2, "each", False, {"Milk": 50}),
        (EGGS, 2, "each", True, {"Eggs": 2, "Milk": 50}),
        (EGGS, 1, "each", False, {"Eggs": 1, "Milk": 50}),
        (MILK, 0.02, "l", False, {"Eggs": 2, "Milk": 30}),
        (MILK, 0.05, "l", False, {"Eggs": 2}),
        (MILK, 1, "each", False, {"Eggs": 2, "Milk": 50}),
    ],
    ids=[
        "the same food",
        "a product of the food",
        "a checked line",
        "partly covered",
        "another unit that converts, partly",
        "another unit that converts, wholly",
        "a unit that does not convert",
    ],
)
async def test_the_open_grocery_lines_of_a_food_family_are_taken_off_what_is_missing(
    kitchen: RealDb,
    food: str,
    amount: float,
    unit: str,
    checked: bool,
    expected: dict[str, float],
) -> None:
    """A line that will not convert subtracts nothing, and the missing
    amount is shown whole without a doubt about the stock."""
    rid = (await omelette(kitchen))["id"]
    assert (await _log(kitchen, rid)).status_code == 201
    if food == "product":
        food = "00000000-0000-4000-8000-0f0000000c01"
        kitchen.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "default_unit, generic_food_id) values (%s, %s, 'food', 'Farm eggs', "
            "'farm eggs', 'each', %s)",
            (food, HOUSEHOLD_ID, EGGS),
        )
    await _on_the_list(food, amount, unit, checked=checked)
    got = await _missing(kitchen, plan_day(1), plan_day(1))
    assert {name: line["amount"] for name, line in got.items()} == expected
    assert [line["unknown"] for line in got.values()] == [False] * len(expected)


async def test_adding_what_is_missing_ends_with_what_the_meals_need_however_often(
    kitchen: RealDb,
) -> None:
    """A list that holds part of it gets the rest, once, and never doubles."""
    rid = (await omelette(kitchen))["id"]
    assert (await _log(kitchen, rid, through=plan_day(2))).status_code == 201
    await _on_the_list(EGGS, 1, "each")
    body = {"from": plan_day(1), "to": plan_day(2)}
    for _ in range(3):
        res = await call(kitchen, MEMBER_ID, "POST", "/missing-foods/grocery", body)
        assert res.status_code == 200, res.text
    assert kitchen.rows(
        "select f.name, sum(l.amount)::float8 from public.grocery_lines l "
        "join public.foods f on f.id = l.food_id group by f.name order by f.name"
    ) == [("Eggs", 4.0), ("Milk", 100.0)]
    assert await _missing(kitchen, plan_day(1), plan_day(2)) == {}


@pytest.mark.parametrize(
    ("grams_first", "rest"),
    [(True, (1, "each")), (False, (100, "g"))],
    ids=["the grams need is first", "the each need is first"],
)
async def test_a_grocery_line_is_spent_once_across_grams_and_each_needs_in_read_and_add(
    kitchen: RealDb, grams_first: bool, rest: tuple[float, str]
) -> None:
    """Plain Eggs has no piece weight, its product weighs 100 g a piece; meals need
    200 g and 2 each and the list holds 3 of the product. The read and the POST agree
    on what is left of the soonest-first split, and the list ends at the need."""
    product = "00000000-0000-4000-8000-0f0000000c02"
    kitchen.execute(
        "update public.foods set grams_per_each = null where id = %s", (EGGS,)
    )
    kitchen.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, generic_food_id, grams_per_each) values (%s, %s, 'food', "
        "'Egg carton', 'egg carton', 'each', %s, 100)",
        (product, HOUSEHOLD_ID, EGGS),
    )
    needs = [(200, "g"), (2, "each")]
    for day, (amount, unit) in zip(
        (1, 2), needs if grams_first else needs[::-1], strict=True
    ):
        made = await call(
            kitchen,
            OWNER_ID,
            "POST",
            "/recipes",
            {"name": f"Need {day}", "yield_portions": 1},
        )
        rid = made.json()["id"]
        added = await call(
            kitchen,
            OWNER_ID,
            "POST",
            f"/recipes/{rid}/ingredients",
            {"food_id": EGGS, "amount": amount, "unit": unit},
        )
        assert added.status_code == 201, added.text
        assert (await _log(kitchen, rid, date=plan_day(day))).status_code == 201
    await _on_the_list(product, 3, "each")
    window = {"from": plan_day(1), "to": plan_day(2)}
    got = await _missing(kitchen, plan_day(1), plan_day(2))
    assert {n: (x["amount"], x["unit"]) for n, x in got.items()} == {"Eggs": rest}
    for _ in range(2):
        res = await call(kitchen, MEMBER_ID, "POST", "/missing-foods/grocery", window)
        assert res.status_code == 200, res.text
    assert kitchen.rows(
        "select f.name, l.amount::float8, l.unit from public.grocery_lines l "
        "join public.foods f on f.id = l.food_id order by l.created_at"
    ) == [("Egg carton", 3.0, "each"), ("Eggs", rest[0], rest[1])]
    assert await _missing(kitchen, plan_day(1), plan_day(2)) == {}


async def test_a_recipe_id_keeps_the_foods_its_meals_need(kitchen: RealDb) -> None:
    """A recipe of another household is a 404, and no ``recipe_id`` reads every food."""
    omelette_id = (await omelette(kitchen))["id"]
    pancakes = await call(
        kitchen, OWNER_ID, "POST", "/recipes", {"name": "Pancakes", "yield_portions": 1}
    )
    assert pancakes.status_code == 201, pancakes.text
    pancake_id = pancakes.json()["id"]
    added = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"/recipes/{pancake_id}/ingredients",
        {"food_id": FLOUR, "amount": 200, "unit": "g"},
    )
    assert added.status_code == 201, added.text
    for rid in (omelette_id, pancake_id):
        assert (await _log(kitchen, rid)).status_code == 201
    day = f"from={plan_day(1)}&to={plan_day(1)}"
    assert sorted(await _missing(kitchen, plan_day(1), plan_day(1))) == [
        "Eggs",
        "Flour",
        "Milk",
    ]
    own = await _missing_read(kitchen, f"{day}&recipe_id={pancake_id}")
    assert [x["display_name"] for x in own.json()["missing"]] == ["Flour"]
    other = await call(
        kitchen,
        OTHER_OWNER_ID,
        "POST",
        "/recipes",
        {"name": "Theirs", "yield_portions": 1},
    )
    assert other.status_code == 201, other.text
    foreign = other.json()["id"]
    res = await _missing_read(kitchen, f"{day}&recipe_id={foreign}")
    assert res.status_code == 404, res.text
    # Past, with a recipe: the reason is still the range's.
    past = await _missing_read(
        kitchen, f"from={plan_day(-2)}&to={plan_day(-1)}&recipe_id={pancake_id}"
    )
    assert past.json() == {
        "missing": [],
        "reason": "past",
        "missing_count": 0,
        "ingredients": [],
    }


async def test_a_recipe_id_still_counts_what_the_other_meals_need_of_its_foods(
    kitchen: RealDb,
) -> None:
    """Two recipes need 2 eggs each and the fridge holds 3: the days lack one, whichever
    recipe is asked about, though the 3 would do for either alone."""
    first = (await omelette(kitchen))["id"]
    second = (await omelette(kitchen))["id"]
    await _stock(kitchen, EGGS, 3, "each")
    for rid in (first, second):
        assert (await _log(kitchen, rid)).status_code == 201
    day = f"from={plan_day(1)}&to={plan_day(1)}"
    for rid in (first, second.upper()):
        read = await _missing_read(kitchen, f"{day}&recipe_id={rid}")
        eggs = {x["display_name"]: x for x in read.json()["missing"]}["Eggs"]
        assert (eggs["amount"], eggs["unit"]) == (1, "each")


@pytest.mark.parametrize(
    ("value", "status"),
    [
        ("", 422),
        ("0", 422),
        ("-1", 422),
        ("not-a-uuid", 422),
        ("00000000-0000-0000-0000-000000000000", 404),
        ("3F2504E0-4F89-11D3-9A0C-0305E82C3301", 404),
        ("id with space", 422),
        ("../x", 422),
        ("a" * 200, 422),
        ("OWN", 200),
    ],
    ids=[
        "empty",
        "zero",
        "negative",
        "not a uuid",
        "the nil id",
        "an upper-case id of nothing",
        "a space",
        "a path",
        "a long run",
        "the recipe's own id, upper-cased",
    ],
)
async def test_an_awkward_recipe_id_is_refused_or_not_found_never_a_500(
    kitchen: RealDb, value: str, status: int
) -> None:
    rid = (await omelette(kitchen))["id"]
    value = rid.upper() if value == "OWN" else value
    res = await _missing_read(
        kitchen, f"from={plan_day(1)}&to={plan_day(1)}&recipe_id={value}"
    )
    assert res.status_code == status, res.text


@pytest.mark.parametrize(
    ("value", "status", "reason"),
    [
        ("", 422, None),
        ("2026-1-5", 422, None),
        ("2026-02-30", 422, None),
        ("0002-11-04", 200, "past"),
        ("1970-01-01", 200, "past"),
        ("9999-12-31", 422, None),
        ("2026-12-31T23:59:60Z", 422, None),
        ("2026-03-08T02:30:00-08:00", 422, None),
    ],
)
async def test_an_awkward_day_is_refused_or_a_past_range_never_a_500(
    kitchen: RealDb, value: str, status: int, reason: str | None
) -> None:
    res = await _missing_read(kitchen, f"from={value}&to={value}")
    assert res.status_code == status, res.text
    if status == 200:
        assert res.json() == {"missing": [], "reason": reason, **_NO_ROWS}


async def test_a_member_already_in_tomorrow_does_not_count_the_households_today(
    kitchen: RealDb,
) -> None:
    """At 20:00 UTC it is already the next day at ``+05:00``: a meal on the day that is
    that member's yesterday is past for them but still today for the household."""
    _fourth_member(kitchen, "+05:00")
    rid = (await omelette(kitchen))["id"]
    real_today = clock.now().date()
    clock.pin_for_tests(
        datetime(real_today.year, real_today.month, real_today.day, 20, tzinfo=UTC)
    )
    try:
        day = plan_day(0)
        fay = [{"member_id": FOURTH_ID, "portions": 1}]
        assert (await _log(kitchen, rid, date=day, people=fay)).status_code == 201
        only_fay = await _missing_read(kitchen, f"from={day}&to={day}")
        assert only_fay.json() == {"missing": [], "reason": "past", **_NO_ROWS}
        assert (await _log(kitchen, rid, date=day)).status_code == 201
        both = await _missing_read(kitchen, f"from={day}&to={day}")
        eggs = next(x for x in both.json()["missing"] if x["display_name"] == "Eggs")
        assert (both.json()["reason"], eggs["amount"], len(eggs["needed_by"])) == (
            None,
            2,
            1,
        )
    finally:
        clock.pin_for_tests(None)


async def test_the_missing_foods_can_be_picked_and_nothing_missing_adds_nothing(
    kitchen: RealDb,
) -> None:
    rid = (await omelette(kitchen))["id"]
    assert (await _log(kitchen, rid)).status_code == 201
    only_milk = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/missing-foods/grocery",
        {"from": plan_day(1), "to": plan_day(1), "food_ids": [MILK]},
    )
    assert [a["display_name"] for a in only_milk.json()["added"]] == ["Milk"]
    none = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/missing-foods/grocery",
        {"from": plan_day(1), "to": plan_day(1), "food_ids": []},
    )
    assert none.json()["added"] == []
    empty = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/missing-foods/grocery",
        {"from": plan_day(5), "to": plan_day(6)},
    )
    assert (empty.status_code, empty.json()["missing"], empty.json()["added"]) == (
        200,
        0,
        [],
    )
    bad = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/missing-foods/grocery",
        {"from": plan_day(2), "to": plan_day(1)},
    )
    assert bad.status_code == 422, bad.text
    assert today() < plan_day(1)


async def test_ate_it_and_a_saved_bulk_delete_of_its_recipe_and_foods_do_not_deadlock(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ate it holds the recipe (``for share``) before the foods it draws, as a recipe
    edit and the Saved bulk delete take them: recipe, then foods. The cook is held
    where it has its foods and fridge items and is about to write the meals; the
    bulk delete of the omelette and Eggs then holds the recipe ``for update`` and
    wants Eggs ``for update``. Either may go first and both finish; neither is the
    deadlock victim."""
    rid = await _stocked(kitchen)
    held = asyncio.Event()
    go = asyncio.Event()
    real_write = service.write_recipe_meals

    async def write(*args: Any, **kwargs: Any) -> Any:
        held.set()
        await go.wait()
        return await real_write(*args, **kwargs)

    monkeypatch.setattr(service, "write_recipe_meals", write)
    cook = asyncio.create_task(
        _cook(
            kitchen,
            rid,
            log_meals=True,
            people=[{"member_id": OWNER_ID, "portions": 1}],
        ),
        context=contextvars.copy_context(),
    )
    await asyncio.wait_for(held.wait(), 10)

    async def notify(*_args: Any, **_kwargs: Any) -> None:
        return None

    deleting = asyncio.create_task(
        service.delete_saved_items(
            OWNER, HOUSEHOLD_ID, [EGGS], [rid], OWNER_ID, True, notify
        ),
        context=contextvars.copy_context(),
    )
    await _waiting_count(kitchen, 1)
    go.set()
    cooked, deleted = await asyncio.wait_for(
        asyncio.gather(cook, deleting, return_exceptions=True), 30
    )
    assert not isinstance(deleted, BaseException), deleted
    assert not isinstance(cooked, BaseException), cooked
    assert cooked.status_code == 200, cooked.text
    assert deleted[:2] == ("applied", 2)


def _recipe_lines(real: RealDb, meal_id: str) -> list[tuple[Any, ...]]:
    return real.rows(
        "select id::text, portions::float8, recipe_version, calories::float8 "
        "from public.meal_items where meal_id = %s",
        (meal_id,),
    )


@pytest.mark.parametrize(
    ("version", "kcal", "stored"),
    [("viewer", MEMBER_PORTION_KCAL, None), ("base", BASE_PORTION_KCAL, "base")],
)
async def test_the_edit_sheet_keeps_the_version_a_recipe_line_was_logged_at(
    kitchen: RealDb, version: str, kcal: int, stored: str | None
) -> None:
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    await _members_version(kitchen, rid)
    mid = await _eat(kitchen, MEMBER_ID, rid, plan_day(1), version=version)
    line = _recipe_lines(kitchen, mid)[0]
    edited = await call(
        kitchen,
        MEMBER_ID,
        "POST",
        f"/api/v1/nutrition/meals/{mid}/sheet-edit",
        {"meal_type": "dinner", "logged_time": "12:00", "item_amounts": {line[0]: 2}},
    )
    assert edited.status_code == 200, edited.text
    assert [(r[1], r[2], r[3]) for r in _recipe_lines(kitchen, mid)] == [
        (2.0, stored, 2.0 * kcal)
    ]


@pytest.mark.parametrize(
    ("version", "kcal", "stored"),
    [("viewer", MEMBER_PORTION_KCAL, None), ("base", BASE_PORTION_KCAL, "base")],
)
async def test_log_again_keeps_the_version_a_recipe_line_was_logged_at(
    kitchen: RealDb, version: str, kcal: int, stored: str | None
) -> None:
    _seed(kitchen)
    rid = (await omelette(kitchen))["id"]
    await _members_version(kitchen, rid)
    mid = await _eat(kitchen, MEMBER_ID, rid, plan_day(1), version=version)
    again = await call(
        kitchen, MEMBER_ID, "POST", f"/api/v1/nutrition/meals/{mid}/again", {}
    )
    assert again.status_code in (200, 201), again.text
    assert sorted(
        kitchen.rows(
            "select mi.calories::float8, mi.recipe_version from public.meal_items mi "
            "join public.meals m on m.id = mi.meal_id where m.user_id = %s",
            (MEMBER_ID,),
        ),
        key=str,
    ) == [(float(kcal), stored), (float(kcal), stored)]


async def test_a_share_document_carries_the_numbers_of_a_food_held_by_a_fallback(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_secrets(monkeypatch)
    recipe = await omelette(kitchen)
    kitchen.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'mcp-share-links', 'true')",
        (HOUSEHOLD_ID,),
    )
    CACHE.invalidate()
    token = await _share(kitchen, {"kind": "recipe", "recipe_id": recipe["id"]})
    before = (await anonymous(kitchen, "GET", f"/share-views/{token}/document")).json()
    eggs = before["ingredients"][0]
    assert eggs["food_name"] == "Eggs"
    # The eggs lose their own numbers and keep an Open Food Facts product's.
    kitchen.execute(
        "update public.foods set calories = null, protein_g = null, carbs_g = null, "
        "fat_g = null, fiber_g = null, sugar_g = null, saturated_fat_g = null, "
        "nutrition_source = null, usual_product_id = null, "
        "fallback_off_code = '0123456789012', fallback_off = %s::jsonb "
        "where id = %s",
        (
            json.dumps(
                {
                    "product_name": "Free Range Eggs",
                    "brands": "Happy Hens",
                    "nutriments": {
                        "energy-kcal_100g": 143,
                        "proteins_100g": 12.6,
                        "carbohydrates_100g": 0.7,
                        "fat_100g": 9.5,
                    },
                }
            ),
            EGGS,
        ),
    )
    after = (await anonymous(kitchen, "GET", f"/share-views/{token}/document")).json()
    food = after["ingredients"][0]["food"]
    assert (food["calories"], food["protein_g"], food["fat_g"]) == (143, 12.6, 9.5)
    assert after["ingredients"][0]["food_name"] == "Eggs"
    assert "Happy Hens" not in json.dumps(after)
    assert "0123456789012" not in json.dumps(after)
    # Every other ingredient is shared as it was.
    assert after["ingredients"][1:] == before["ingredients"][1:]


# ============================================================================
# The lock races: each write that checks a food's numbers against each write that takes
# the same rows, on real Postgres with ``strict-macros`` on (``race_pairs`` names the
# pairs, ``race_pair`` says how they meet). This file runs a quarter of them; the kitchen, foods and nutrition route tests run the rest.
# ============================================================================

SHARE = race_pairs(3)


@pytest.mark.parametrize(("first", "second"), SHARE, ids=[f"{a}-{b}" for a, b in SHARE])
async def test_two_checked_writes_never_lose_a_lock_race(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch, first: str, second: str
) -> None:
    await race_pair(kitchen, monkeypatch, first, second)
