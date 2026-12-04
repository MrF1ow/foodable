"""``/api/v1/recipes``: recipes, ingredients, a person's version and portions, cooking,
the plan and share links, for each kind of signed-in person; another household's
recipe is 404; a cook keeps the ledger whole and does not deadlock with an eat."""

import asyncio
from pathlib import Path
from typing import Any

import psycopg
import pytest

from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.flags import CACHE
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
    EGGS,
    FLOUR,
    FOREIGN_FOOD,
    FRIDGE,
    MILK,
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


async def test_a_visitor_reads_a_live_share_link_as_typescript_shows_it(
    kitchen: RealDb, tmp_path: Path
) -> None:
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
    kitchen: RealDb, tmp_path: Path
) -> None:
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
