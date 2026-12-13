"""``/api/v1/recipes``: recipes, ingredients, a person's version and portions, cooking,
the plan and share links, for each kind of signed-in person; another household's
recipe is 404; a cook keeps the ledger whole and does not deadlock with an eat."""

import asyncio
import contextvars
import hashlib
import itertools
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any, LiteralString

import httpx
import psycopg
import pytest

from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.db import Tx, run
from foodable_api.core.errors import CONCURRENT_CHANGE, ApiError, Code
from foodable_api.core.flags import CACHE
from foodable_api.domains.foods import service as foods_service
from foodable_api.domains.foods.repository import FoodsStore
from foodable_api.domains.kitchen import service as kitchen_service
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
    ts,
)
from tests.domains.recipes.conftest import OWNER, plan_day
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


async def test_a_plan_is_made_and_removed(kitchen: RealDb) -> None:
    recipe = await omelette(kitchen)
    made = await call(
        kitchen,
        MEMBER_ID,
        "POST",
        "/plans",
        {"recipe_id": recipe["id"], "date": plan_day(), "slot": "dinner"},
    )
    assert made.status_code == 201, made.text
    plan = made.json()
    assert plan["already_planned"] is False
    assert (plan["plan"]["recipe_name"], plan["plan"]["servings"]) == ("Omelette", 2)
    gone = await call(kitchen, MEMBER_ID, "DELETE", f"/plans/{plan['plan']['plan_id']}")
    assert gone.status_code == 204
    again = await call(
        kitchen, MEMBER_ID, "DELETE", f"/plans/{plan['plan']['plan_id']}"
    )
    assert again.status_code == 404
    assert kitchen.scalar("select count(*) from public.recipe_plans") == 0


@pytest.mark.parametrize(
    "person",
    [OTHER_OWNER_ID, LONER_ID, "00000000-0000-4000-8000-0000000000ff"],
    ids=["another household's owner", "no household", "nobody"],
)
async def test_a_plan_for_someone_outside_the_household_is_refused(
    kitchen: RealDb, person: str
) -> None:
    """As TS's web Add to plan: every named person is a member of the household,
    else 422 with its words and no plan."""
    recipe = await omelette(kitchen)
    made = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/plans",
        {
            "recipe_id": recipe["id"],
            "date": plan_day(),
            "slot": "dinner",
            "member_ids": [MEMBER_ID, person],
        },
    )
    assert made.status_code == 422, made.text
    assert made.json()["detail"] == "Pick people who are in the household."
    assert kitchen.scalar("select count(*) from public.recipe_plans") == 0
    assert kitchen.scalar("select count(*) from public.plan_rules") == 0
    named = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/plans",
        {
            "recipe_id": recipe["id"],
            "date": plan_day(),
            "slot": "dinner",
            "member_ids": [MEMBER_ID.upper(), ADMIN_ID],
        },
    )
    assert named.status_code == 201, named.text
    assert named.json()["plan"]["member_ids"] == [MEMBER_ID, ADMIN_ID]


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
    }
    left = kitchen.rows(
        "select food_id::text, amount::float8 from public.fridge_items order by 1"
    )
    assert left == [(EGGS, 2.0), (MILK, 900.0)]
    assert await ledger_holds() == []


async def test_a_cook_that_fails_takes_back_the_portion_it_logged(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cook sheet logs one portion first; when the cook then fails, that meal
    goes again, so nothing is left behind."""
    recipe = await omelette(kitchen)

    async def refuses(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("the ledger is down")

    monkeypatch.setattr(service, "cook_recipe", refuses)
    cooked = await call(
        kitchen,
        OWNER_ID,
        "POST",
        f"/recipes/{recipe['id']}/cook",
        {
            "total_portions": 2,
            "log_serving": True,
            "meal_type": "dinner",
            "submit_key": "k-fail",
        },
    )
    assert cooked.status_code == 500, cooked.text
    assert kitchen.scalar("select count(*) from public.meals") == 0
    assert kitchen.scalar("select count(*) from public.meal_items") == 0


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


async def test_a_plan_entry_moves_and_the_weeks_missing_foods_go_on_the_list(
    kitchen: RealDb,
) -> None:
    rid = (await omelette(kitchen))["id"]
    made = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/plans",
        {"recipe_id": rid, "date": plan_day(), "slot": "lunch"},
    )
    assert made.status_code == 201, made.text
    plan_id = made.json()["plan"]["plan_id"]
    moved = await call(
        kitchen,
        MEMBER_ID,
        "PATCH",
        f"/plans/{plan_id}",
        {"date": plan_day(3), "slot": "dinner", "servings": 3},
    )
    assert moved.status_code == 200, moved.text
    got = moved.json()
    assert (got["plan"]["date"], got["plan"]["slot"], got["plan"]["servings"]) == (
        plan_day(3),
        "dinner",
        3,
    )
    assert got["changed"] is True
    missing = "00000000-0000-4220-8000-0c0000000009"
    assert (
        await call(kitchen, OWNER_ID, "PATCH", f"/plans/{missing}", {"slot": "lunch"})
    ).status_code == 404
    assert (
        await call(
            kitchen, OTHER_OWNER_ID, "PATCH", f"/plans/{plan_id}", {"slot": "lunch"}
        )
    ).status_code == 404
    added = await call(kitchen, MEMBER_ID, "POST", "/plans/missing/grocery", {})
    assert added.status_code == 200, added.text
    assert sorted(a["display_name"] for a in added.json()["added"]) == ["Eggs", "Milk"]
    again = await call(kitchen, MEMBER_ID, "POST", "/plans/missing/grocery", {})
    assert again.json()["added"] == []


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


async def test_plan_rows_hold_the_days_asked_for(kitchen: RealDb) -> None:
    rid = (await omelette(kitchen))["id"]
    day = plan_day(2)
    made = await call(
        kitchen,
        OWNER_ID,
        "POST",
        "/plans",
        {"recipe_id": rid, "date": day, "slot": "dinner", "servings": 3},
    )
    assert made.status_code == 201, made.text
    assert made.json()["planned_servings"] == 3
    assert made.json()["asked_servings"] == 3
    rows = (await call(kitchen, MEMBER_ID, "GET", "/plan-rows")).json()
    assert [(p["date"], p["slot"], p["servings"]) for p in rows["plans"]] == [
        (day, "dinner", 3)
    ]
    assert isinstance(rows["timezone"], str)
    assert rows["timezone"] != ""
    short = (await call(kitchen, MEMBER_ID, "GET", "/plan-rows?days=1")).json()
    assert short["plans"] == []
    for days in (0, 58):
        refused = await call(kitchen, MEMBER_ID, "GET", f"/plan-rows?days={days}")
        assert refused.status_code == 422
        assert refused.json()["detail"] == "Ask for 1 to 57 days."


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


async def test_the_cook_sheet_logs_one_serving_once_per_submit(kitchen: RealDb) -> None:
    rid = (await omelette(kitchen))["id"]
    body: dict[str, Any] = {
        "total_portions": 2,
        "log_serving": True,
        "meal_type": "breakfast",
        "submit_key": "k-1",
    }
    first = await call(kitchen, OWNER_ID, "POST", f"/recipes/{rid}/cook", body)
    assert first.status_code == 200, first.text
    assert first.json()["already_cooked"] is False
    again = await call(kitchen, OWNER_ID, "POST", f"/recipes/{rid}/cook", body)
    assert again.json()["already_cooked"] is True
    meals = kitchen.rows(
        "select meal_type, description from public.meals where user_id = %s",
        (OWNER_ID,),
    )
    assert meals == [("breakfast", "1 portion Omelette")]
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
    assert page["week"]["plans"] == []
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
    week = (
        await call(kitchen, MEMBER_ID, "GET", "/api/v1/views/recipe-pages/week")
    ).json()
    assert week["page"]["week"]["plans"] == []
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


async def test_a_meal_of_a_recipe_racing_a_delete_of_the_recipe_is_kept(
    kitchen: RealDb,
) -> None:
    """A meal logging a portion of the recipe waits for its delete, then is kept as
    a meal logged just before the delete is: its item names no recipe any more."""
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
    assert logged.status_code == 201, logged.text
    assert kitchen.rows(
        "select label, recipe_id from public.meal_items"
    ) == [("Omelette", None)]  # fmt: skip
