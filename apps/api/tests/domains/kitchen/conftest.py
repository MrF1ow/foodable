"""The real-schema fixtures of the core tests, for the kitchen domain, and a kitchen
to work in: a fridge location, a store with three sections, and foods (eggs counted
by the each at 50 g, milk by the millilitre at 1.03 g, flour with no factors at all,
and kitchen roll, a supply)."""

import asyncio
import itertools
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

import psycopg
import pytest
from fastmcp import FastMCP
from psycopg import sql

from foodable_api.core import db, food_source
from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.db import Pools, run
from foodable_api.core.errors import CONCURRENT_CHANGE
from foodable_api.core.mcp import RecordedTool, SentAsRecorded
from foodable_api.domains.foods import service as foods_service
from foodable_api.domains.foods.repository import FoodsStore
from foodable_api.domains.kitchen import repository as repo
from foodable_api.domains.kitchen import service, tools
from foodable_api.domains.recipes import tools as recipe_tools
from tests.core.conftest import (
    HOUSEHOLD_ID,
    OTHER_HOUSEHOLD_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    fresh_flag_cache,
    migrated_core_template,
    real_db,
    real_db_name,
    seed_household,
    served,
)
from tests.domains.foods.conftest import set_strict_macros
from tests.domains.household.conftest import _as  # pyright: ignore[reportPrivateUsage]
from tests.support.pg import APP_ROLE, TempPostgres, copy_database
from tests.support.ts_server import run_ts, user_actor

__all__ = [
    "fresh_flag_cache",
    "migrated_core_template",
    "real_db",
    "real_db_name",
]

FRIDGE = "00000000-0000-4000-8000-0b0000000001"
PANTRY = "00000000-0000-4000-8000-0b0000000002"
OTHER_FRIDGE = "00000000-0000-4000-8000-0b0000000009"
STORE = "00000000-0000-4000-8000-030000000001"
SECOND_STORE = "00000000-0000-4000-8000-030000000002"
OTHER_STORE = "00000000-0000-4000-8000-030000000009"
PRODUCE = "00000000-0000-4000-8000-040000000001"
DAIRY = "00000000-0000-4000-8000-040000000002"
OTHER_SECTION = "00000000-0000-4000-8000-040000000003"
SECOND_OTHER = "00000000-0000-4000-8000-040000000004"
FOREIGN_OTHER = "00000000-0000-4000-8000-040000000009"
EGGS = "00000000-0000-4000-8000-060000000001"
MILK = "00000000-0000-4000-8000-060000000002"
FLOUR = "00000000-0000-4000-8000-060000000003"
ROLL = "00000000-0000-4000-8000-060000000004"
FOREIGN_FOOD = "00000000-0000-4000-8000-060000000009"


def seed_kitchen(real: RealDb) -> None:
    ids = {
        "h": HOUSEHOLD_ID,
        "oh": OTHER_HOUSEHOLD_ID,
        "fridge": FRIDGE,
        "pantry": PANTRY,
        "other_fridge": OTHER_FRIDGE,
        "store": STORE,
        "second": SECOND_STORE,
        "other_store": OTHER_STORE,
        "produce": PRODUCE,
        "dairy": DAIRY,
        "other": OTHER_SECTION,
        "second_other": SECOND_OTHER,
        "foreign_other": FOREIGN_OTHER,
        "eggs": EGGS,
        "milk": MILK,
        "flour": FLOUR,
        "roll": ROLL,
        "foreign": FOREIGN_FOOD,
    }
    real.execute(
        "insert into public.fridge_locations (id, household_id, name, sort_order) "
        "values (%(fridge)s, %(h)s, 'Fridge', 0), (%(pantry)s, %(h)s, 'Pantry', 1), "
        "(%(other_fridge)s, %(oh)s, 'Fridge', 0)",
        ids,
    )
    real.execute(
        "insert into public.grocery_stores (id, household_id, name, sort_order) "
        "values (%(store)s, %(h)s, 'Corner shop', 0), "
        "(%(second)s, %(h)s, 'Market', 1), (%(other_store)s, %(oh)s, 'Theirs', 0)",
        ids,
    )
    real.execute(
        "insert into public.grocery_sections (id, household_id, store_id, name, "
        "sort_order, hidden, is_other) values "
        "(%(produce)s, %(h)s, %(store)s, 'Produce', 0, false, false), "
        "(%(dairy)s, %(h)s, %(store)s, 'Dairy', 1, false, false), "
        "(%(other)s, %(h)s, %(store)s, 'Other', 2, false, true), "
        "(%(second_other)s, %(h)s, %(second)s, 'Other', 0, false, true), "
        "(%(foreign_other)s, %(oh)s, %(other_store)s, 'Other', 0, false, true)",
        ids,
    )
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, grams_per_each, grams_per_ml) values "
        "(%(eggs)s, %(h)s, 'food', 'Eggs', 'eggs', 'each', 50, null), "
        "(%(milk)s, %(h)s, 'food', 'Milk', 'milk', 'ml', null, 1.03), "
        "(%(flour)s, %(h)s, 'food', 'Flour', 'flour', 'g', null, null), "
        "(%(roll)s, %(h)s, 'supply', 'Kitchen roll', 'kitchen roll', 'each', null, "
        "null), "
        "(%(foreign)s, %(oh)s, 'food', 'Eggs', 'eggs', 'each', 50, null)",
        ids,
    )


@pytest.fixture
def kitchen(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    seed_kitchen(real_db)
    return real_db


def ts(
    real: RealDb, tmp_path: Path, body: str, user_id: str = OWNER_ID, **input_: Any
) -> Any:
    """``body`` run by the TypeScript server as ``user_id`` on this database."""
    return run_ts(
        real.owner_url,
        real.app_url,
        tmp_path,
        body,
        actor=user_actor(user_id, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        userId=user_id,
        **input_,
    )


async def call_tool(
    actor: UserActor | HouseholdActor, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """The tool's ``tools/call`` result, as the bearer ``actor`` calls it."""
    mcp = FastMCP("kitchen")
    tools.register(mcp)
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


# ---- two copies of one seeded database: the api's and TypeScript's


@dataclass(frozen=True, slots=True)
class Twins:
    mixed: RealDb
    ts_owner_url: str
    ts_app_url: str


def _database(pg: TempPostgres, template: str) -> str:
    return copy_database(pg, template, "kitchen")


def _drop(pg: TempPostgres, name: str) -> None:
    with pg.admin() as conn:
        conn.execute(
            sql.SQL("drop database if exists {} with (force)").format(
                sql.Identifier(name)
            )
        )


@pytest.fixture
async def twins(pg: TempPostgres, migrated_core_template: str) -> AsyncIterator[Twins]:
    """One seeded kitchen, copied twice: ``mixed`` (the api's pools installed, written
    by both servers) and TypeScript's alone."""
    seed = _database(pg, migrated_core_template)
    names = [seed]
    pools: Pools | None = None
    try:
        seed_url = pg.url_for("postgres", seed)
        seeded = RealDb(seed_url, "", cast("Pools", None))
        seed_household(seeded)
        seed_kitchen(seeded)
        mixed, alone = _database(pg, seed), _database(pg, seed)
        names += [mixed, alone]
        owner, app = pg.url_for("postgres", mixed), pg.url_for(APP_ROLE, mixed)
        pools = await Pools.open(owner, app)
        db.install(pools)
        yield Twins(
            mixed=RealDb(owner_url=owner, app_url=app, pools=pools),
            ts_owner_url=pg.url_for("postgres", alone),
            ts_app_url=pg.url_for(APP_ROLE, alone),
        )
    finally:
        if pools is not None:
            db.uninstall()
            await pools.close()
        for name in reversed(names):
            _drop(pg, name)


def kitchen_rows(url: str) -> dict[str, list[tuple[Any, ...]]]:
    """The household's fridge items and stock movements as both servers must leave
    them: everything but ids, times and the meal a movement names."""
    with psycopg.connect(url, autocommit=True) as conn:
        items = conn.execute(
            "select food_id::text, location_id::text, kind, display_name, "
            "amount::float8, unit, expires_on::text from public.fridge_items "
            "where household_id = %s order by 1, 2, 7, 5",
            (HOUSEHOLD_ID,),
        ).fetchall()
        movements = conn.execute(
            "select food_id::text, delta::float8, unit, reason, "
            "fridge_item_id is not null, grocery_line_id is not null "
            "from public.stock_movements where household_id = %s "
            "order by created_at, 1, 2",
            (HOUSEHOLD_ID,),
        ).fetchall()
    return {"items": items, "movements": movements}


async def ledger_holds() -> list[str]:
    """The foods whose items do not add up to their movements (none, when it holds)."""
    owner = UserActor(OWNER_ID, HOUSEHOLD_ID)
    async with run(owner) as tx:
        items = await service.list_items(tx, HOUSEHOLD_ID)
        movements = [
            service.movement_from_row(r)
            for r in await repo.list_movements(tx, HOUSEHOLD_ID)
        ]
        broken: list[str] = []
        for food_id in (EGGS, MILK, FLOUR):
            store = service.FoodsStore(tx)
            food = await service.foods.find_food_by_id(store, HOUSEHOLD_ID, food_id)
            per_serving = await service.foods.per_serving_in_use(
                store, HOUSEHOLD_ID, food
            )
            if not service.ledger_matches_stock(
                items, movements, food, per_serving=per_serving
            ):
                broken.append(food.name)
    return broken


# ============================================================================
# The lock races: every write that checks a food's numbers (``strict-macros`` on) against
# each other write that takes the same rows, on real Postgres. The route test files of
# the kitchen, foods, nutrition and recipes domains each run a share of the pairs
# (``race_pairs``), so the files run on different workers.
#
# A round holds the first write after it has taken its first rows (``Gate``), lets the
# second run until it waits for a lock (or finishes), and releases the first: each pair
# meets in the one order a lock cycle needs, and the round waits for that event, never
# for a time. Rounds are not random: ``RACE_ROUNDS`` is each start order against each id
# order (the foods of a round sort ascending or descending), as a cycle needs two rows
# taken in opposite orders.
# ============================================================================

MACRO_COLUMNS = ("calories", "protein_g", "carbs_g", "fat_g")
RACE_ROUNDS = ((True, True), (True, False), (False, True), (False, False))
"""(the foods' ids ascend, the first write named is started first)."""
HOW_LONG = 30
"""Seconds a second write may take to finish or to wait for a lock (it is a bug when it
does neither)."""


@dataclass(frozen=True)
class Answer:
    """What a tool answers, as far as ``no_fault`` and the rounds read it."""

    status_code: int
    text: str


class Round:
    """The rows one round races over: a short food and a second short food, a plain food
    with its own numbers, a grocery line for the short food, a plain food with a
    product that has a barcode (and numbers) that Open Food Facts has more to say about
    (so a barcode add writes it), a recipe line for ``recipe-swap``, and two plain foods
    without numbers that each have a product with only its calories: ``sprod`` is just
    filed under ``splain``, ``uprod`` is the usual of ``uplain``. The ids of the nine
    foods sort ascending or descending, never in a random order, so each plain food
    sorts above its product in half the rounds."""

    def __init__(self, ids: list[str], recipe: str, ingredient: str) -> None:
        (
            self.food,
            self.other,
            self.plain,
            self.shelf,
            self.pack,
            self.splain,
            self.sprod,
            self.uplain,
            self.uprod,
        ) = ids
        self.recipe = recipe
        self.ingredient = ingredient
        self.line = str(uuid.uuid4())
        self.tag = self.food[:8]
        self.food_name = f"race food {self.tag}"
        self.fresh_name = f"zucchini {self.tag}"
        digits = int(self.pack.replace("-", "")[:12], 16) % 10**12
        self.barcode = f"4{digits:012d}"

    @staticmethod
    async def make(
        watch: psycopg.AsyncConnection[Any],
        recipe: str,
        ingredient: str,
        *,
        ascending: bool,
    ) -> Round:
        ids = sorted(str(uuid.uuid4()) for _ in range(9))
        r = Round(ids if ascending else ids[::-1], recipe, ingredient)
        await watch.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "calories, protein_g, carbs_g, fat_g, nutrition_source, generic_food_id) "
            "values "
            "(%(food)s, %(h)s, 'food', %(n1)s, %(n1)s, 10, null, null, null, 'manual', "
            "null), "
            "(%(other)s, %(h)s, 'food', %(n2)s, %(n2)s, null, null, null, null, null, "
            "null), "
            "(%(plain)s, %(h)s, 'food', %(n3)s, %(n3)s, 100, 1, 2, 3, 'manual', null), "
            "(%(shelf)s, %(h)s, 'food', %(n4)s, %(n4)s, 100, 1, 2, 3, 'manual', null), "
            "(%(pack)s, %(h)s, 'food', %(n5)s, %(n5)s, 100, 1, 2, 3, 'manual', "
            "%(shelf)s), "
            "(%(splain)s, %(h)s, 'food', %(n6)s, %(n6)s, null, null, null, null, null, "
            "null), "
            "(%(sprod)s, %(h)s, 'food', %(n7)s, %(n7)s, 50, null, null, null, 'manual', "
            "%(splain)s), "
            "(%(uplain)s, %(h)s, 'food', %(n8)s, %(n8)s, null, null, null, null, null, "
            "null), "
            "(%(uprod)s, %(h)s, 'food', %(n9)s, %(n9)s, 50, null, null, null, 'manual', "
            "%(uplain)s)",
            {
                "food": r.food,
                "other": r.other,
                "plain": r.plain,
                "shelf": r.shelf,
                "pack": r.pack,
                "splain": r.splain,
                "sprod": r.sprod,
                "uplain": r.uplain,
                "uprod": r.uprod,
                "h": HOUSEHOLD_ID,
                "n1": r.food_name,
                "n2": f"race other {r.tag}",
                "n3": f"race plain {r.tag}",
                "n4": f"race shelf {r.tag}",
                "n5": f"race pack {r.tag}",
                "n6": f"race short plain {r.tag}",
                "n7": f"race short product {r.tag}",
                "n8": f"race usual plain {r.tag}",
                "n9": f"race usual product {r.tag}",
            },
        )
        await watch.execute(
            "update public.foods set usual_product_id = %s where id = %s",
            (r.uprod, r.uplain),
        )
        await watch.execute(
            "insert into public.food_barcodes (household_id, barcode, food_id) "
            "values (%s, %s, %s)",
            (HOUSEHOLD_ID, r.barcode, r.pack),
        )
        await watch.execute(
            "insert into public.grocery_lines (id, household_id, store_id, "
            "section_id, kind, display_name, amount, unit, food_id, source) values "
            "(%s, %s, %s, %s, 'food', %s, 1, 'each', %s, 'manual')",
            (r.line, HOUSEHOLD_ID, STORE, PRODUCE, r.food_name, r.food),
        )
        return r


def macros(calories: int) -> dict[str, str]:
    return {
        "basis": "per_100g",
        "calories": str(calories),
        "protein_g": "4",
        "carbs_g": "20",
        "fat_g": "2",
    }


type Call = Callable[[Any, Round, int], Awaitable[Any]]


def op(
    method: str, path: Callable[[Round], str], body: Callable[[Round, int], Any]
) -> Call:
    async def go(client: Any, r: Round, calories: int) -> Any:
        return await client.request(method, path(r), json=body(r, calories))

    return go


async def by_barcode_tool(client: Any, r: Round, calories: int) -> Answer:
    """``add_recipe_ingredient`` with a barcode (the tool is the only way in)."""
    mcp = FastMCP("races")
    recipe_tools.register(mcp)
    found = await mcp.get_tool("add_recipe_ingredient")
    assert isinstance(found, RecordedTool)
    with _as(UserActor(OWNER_ID, HOUSEHOLD_ID)):
        answered = await found.run(
            {"recipe_id": r.recipe, "barcode": r.barcode, "amount": 50, "unit": "g"}
        )
    result = (
        cast("SentAsRecorded", answered)
        .to_mcp_result()
        .model_dump(mode="json", by_alias=True, exclude_none=True)
    )
    return Answer(
        400 if result.get("isError") else 201, str(result["content"][0]["text"])
    )


KITCHEN = "/api/v1/kitchen"
FOODS = "/api/v1/foods/foods"
RECIPES = "/api/v1/recipes/recipes"


@dataclass(frozen=True)
class Write:
    """One write of a race: its call, and whose numbers it saves when it carries
    ``macros`` (the short food, the new name, the short product or the short usual
    product), or ``None`` for one that saves none."""

    call: Call
    saves: Literal["food", "fresh", "product", "usual"] | None = None


WRITES: dict[str, Write] = {
    # The writes that save ``macros`` for the short food, named by id or by name.
    "fridge": Write(
        op(
            "POST",
            lambda r: f"{KITCHEN}/fridge-items",
            lambda r, c: {
                "location_id": FRIDGE,
                "kind": "food",
                "food_id": r.food,
                "amount": 100,
                "unit": "g",
                "macros": macros(c),
            },
        ),
        "food",
    ),
    "grocery": Write(
        op(
            "POST",
            lambda r: f"{KITCHEN}/grocery-lines",
            lambda r, c: {
                "kind": "food",
                "food_id": r.food,
                "amount": 100,
                "unit": "g",
                "macros": macros(c),
            },
        ),
        "food",
    ),
    "new-name": Write(
        op(
            "POST",
            lambda r: f"{KITCHEN}/grocery-lines",
            lambda r, c: {
                "kind": "food",
                "name": r.fresh_name,
                "amount": 1,
                "unit": "each",
                "macros": macros(c),
            },
        ),
        "fresh",
    ),
    "meal": Write(
        op(
            "POST",
            lambda r: "/api/v1/nutrition/meals",
            lambda r, c: {
                "meal_type": "dinner",
                "items": [
                    {"food_id": r.food, "amount": 100, "unit": "g", "macros": macros(c)}
                ],
            },
        ),
        "food",
    ),
    "meal-mixed": Write(
        op(
            "POST",
            lambda r: "/api/v1/nutrition/meals",
            lambda r, c: {
                "meal_type": "dinner",
                "items": [
                    {"recipe_id": r.recipe, "portions": 1},
                    {
                        "food_id": r.food,
                        "amount": 100,
                        "unit": "g",
                        "macros": macros(c),
                    },
                ],
            },
        ),
        "food",
    ),
    "recipe": Write(
        op(
            "POST",
            lambda r: f"{RECIPES}/{r.recipe}/ingredients",
            lambda r, c: {
                "food_id": r.food,
                "amount": 100,
                "unit": "g",
                "macros": macros(c),
            },
        ),
        "food",
    ),
    "recipe-name": Write(
        op(
            "POST",
            lambda r: f"{RECIPES}/{r.recipe}/ingredients",
            lambda r, c: {
                "name": r.food_name,
                "amount": 100,
                "unit": "g",
                "macros": macros(c),
            },
        ),
        "food",
    ),
    "recipe-swap": Write(
        op(
            "PATCH",
            lambda r: f"{RECIPES}/{r.recipe}/ingredients/{r.ingredient}",
            lambda r, c: {"food_name": r.food_name, "macros": macros(c)},
        ),
        "food",
    ),
    "recipe-new-name": Write(
        op(
            "POST",
            lambda r: f"{RECIPES}/{r.recipe}/ingredients",
            lambda r, c: {
                "name": r.fresh_name,
                "amount": 100,
                "unit": "g",
                "macros": macros(c),
            },
        ),
        "fresh",
    ),
    "recipe-swap-new": Write(
        op(
            "PATCH",
            lambda r: f"{RECIPES}/{r.recipe}/ingredients/{r.ingredient}",
            lambda r, c: {"food_name": r.fresh_name, "macros": macros(c)},
        ),
        "fresh",
    ),
    "variant": Write(
        op(
            "POST",
            lambda r: f"{RECIPES}/{r.recipe}/variants/me/changes",
            lambda r, c: {
                "action": "add",
                "food_id": r.food,
                "amount": 100,
                "unit": "g",
                "macros": macros(c),
            },
        ),
        "food",
    ),
    "variant-swap": Write(
        op(
            "POST",
            lambda r: f"{RECIPES}/{r.recipe}/variants/me/changes",
            lambda r, c: {
                "action": "food",
                "ingredient_id": r.ingredient,
                "food_id": r.food,
                "amount": 100,
                "unit": "g",
                "macros": macros(c),
            },
        ),
        "food",
    ),
    "usual": Write(
        op(
            "PUT",
            lambda r: f"{FOODS}/{r.plain}/usual-product",
            lambda r, c: {"product_id": r.food, "macros": macros(c)},
        ),
        "food",
    ),
    "file": Write(
        op(
            "POST",
            lambda r: f"{FOODS}/{r.plain}/products",
            lambda r, c: {"product_id": r.food, "macros": macros(c)},
        ),
        "food",
    ),
    # The writes that check the numbers of a product that has them, found by barcode
    # (Open Food Facts fills it first) or by id.
    "grocery-barcode": Write(
        op(
            "POST",
            lambda r: f"{KITCHEN}/grocery-lines",
            lambda r, c: {
                "kind": "food",
                "barcode": r.barcode,
                "amount": 1,
                "unit": "each",
            },
        )
    ),
    "fridge-barcode": Write(
        op(
            "POST",
            lambda r: f"{KITCHEN}/fridge-items",
            lambda r, c: {
                "location_id": FRIDGE,
                "kind": "food",
                "barcode": r.barcode,
                "amount": 1,
                "unit": "each",
            },
        )
    ),
    "recipe-barcode": Write(by_barcode_tool),
    "scan": Write(
        op(
            "POST",
            lambda r: "/api/v1/foods/scans",
            lambda r, c: {"barcode": r.barcode},
        )
    ),
    "file-barcode": Write(
        op(
            "POST",
            lambda r: f"{FOODS}/{r.plain}/products",
            lambda r, c: {"barcode": r.barcode},
        )
    ),
    "recipe-pack": Write(
        op(
            "POST",
            lambda r: f"{RECIPES}/{r.recipe}/ingredients",
            lambda r, c: {"food_id": r.pack, "amount": 100, "unit": "g"},
        )
    ),
    # The writes whose numbers land on a short product: a product just filed under a
    # plain food, and the usual product of one (the plain food is the one named).
    "short-product": Write(
        op(
            "POST",
            lambda r: f"{KITCHEN}/fridge-items",
            lambda r, c: {
                "location_id": FRIDGE,
                "kind": "food",
                "food_id": r.sprod,
                "amount": 1,
                "unit": "g",
                "macros": macros(c),
            },
        ),
        "product",
    ),
    "short-usual": Write(
        op(
            "POST",
            lambda r: f"{KITCHEN}/fridge-items",
            lambda r, c: {
                "location_id": FRIDGE,
                "kind": "food",
                "food_id": r.uplain,
                "amount": 1,
                "unit": "g",
                "macros": macros(c),
            },
        ),
        "usual",
    ),
    # What else touches the same rows.
    "edit-short-product": Write(
        op("PATCH", lambda r: f"{FOODS}/{r.sprod}", lambda r, c: {"calories": 60})
    ),
    "edit-short-usual": Write(
        op("PATCH", lambda r: f"{FOODS}/{r.uprod}", lambda r, c: {"calories": 60})
    ),
    "edit": Write(
        op("PATCH", lambda r: f"{FOODS}/{r.food}", lambda r, c: {"calories": 150})
    ),
    "edit-product": Write(
        op("PATCH", lambda r: f"{FOODS}/{r.pack}", lambda r, c: {"calories": 150})
    ),
    "merge": Write(
        op(
            "POST",
            lambda r: "/api/v1/foods/merges",
            lambda r, c: {"keep_id": r.other, "drop_id": r.food},
        )
    ),
    "put-away": Write(
        op(
            "POST",
            lambda r: f"{KITCHEN}/grocery-lines/{r.line}/put-away",
            lambda r, c: {"location_id": FRIDGE},
        )
    ),
}
SHORT_PAIRS = (
    ("short-product", "edit-short-product"),
    ("short-usual", "edit-short-usual"),
)
"""The numbers saved on a short product, and on the short usual product of the plain
food that was named, each against an edit of that product."""
SHORT = {name for pair in SHORT_PAIRS for name in pair}
SAVING = tuple(
    name for name, w in WRITES.items() if w.saves is not None and name not in SHORT
)
CHECKING = (
    "grocery-barcode",
    "fridge-barcode",
    "recipe-barcode",
    "scan",
    "file-barcode",
    "recipe-pack",
)
TOUCHING = ("edit", "merge", "put-away")


def race_pairs(share: int, of: int = 4) -> list[tuple[str, str]]:
    """Every pair of writes that is raced, dealt over ``of`` files: ``share`` (0-based)
    is one file's. A write against itself and against each other write that checks
    numbers; each write that saves ``macros`` against an edit of its food, a merge of
    it and a put-away of a grocery line for it; each barcode add against an edit of the
    product it finds. ``SHORT_PAIRS`` are raced by a test of their own."""
    pairs = list(itertools.combinations_with_replacement(SAVING + CHECKING, 2))
    pairs += [(w, other) for w in SAVING for other in TOUCHING]
    pairs += [(w, "edit-product") for w in CHECKING]
    return pairs[share::of]


def no_fault(answer: Any) -> list[str]:
    """Why an answer is a fault: a lost lock race, or a server error."""
    found: list[str] = []
    if answer.status_code >= 500:
        found.append(f"{answer.status_code}: {answer.text}")
    if CONCURRENT_CHANGE in answer.text:
        found.append(f"lost a lock race: {answer.text}")
    return found


@dataclass
class Gate:
    """Holds the write that carries it after its first rows are taken until ``release``."""

    entered: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)


HELD: ContextVar[Gate | None] = ContextVar("held", default=None)


def hold_the_first_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """The write that carries the gate stops at the first of four points: right after
    it has locked foods, saved the numbers it carries, filled a food from Open Food
    Facts, or made a food (its row still uncommitted); and Open Food Facts answers every
    barcode with the same hit, so a barcode add of ``Round.pack`` writes it."""

    async def hold() -> None:
        gate = HELD.get()
        if gate is not None and not gate.entered.is_set():
            gate.entered.set()
            await gate.release.wait()

    lock = FoodsStore.lock_foods
    save = foods_service._save_typed_macros  # pyright: ignore[reportPrivateUsage]
    fill = foods_service.apply_hit_quality
    make = foods_service.insert_food

    async def lock_then_wait(store: FoodsStore, household_id: str, modes: Any) -> Any:
        got = await lock(store, household_id, modes)
        if modes:
            await hold()
        return got

    async def save_then_wait(*args: Any) -> Any:
        saved = await save(*args)
        await hold()
        return saved

    async def fill_then_wait(*args: Any, **kwargs: Any) -> Any:
        filled = await fill(*args, **kwargs)
        await hold()
        return filled

    async def make_then_wait(*args: Any, **kwargs: Any) -> Any:
        made = await make(*args, **kwargs)
        await hold()
        return made

    async def lookup(code: str) -> dict[str, Any]:
        return {
            "name": "Race pack",
            "brand": "Acme",
            "per_100": {
                "calories": 100,
                "protein_g": 1,
                "carbs_g": 2,
                "fat_g": 3,
                "saturated_fat_g": 0.5,
            },
            "nutrition_basis": "100g",
            "serving": "100g",
        }

    monkeypatch.setattr(FoodsStore, "lock_foods", lock_then_wait)
    monkeypatch.setattr(foods_service, "_save_typed_macros", save_then_wait)
    monkeypatch.setattr(foods_service, "apply_hit_quality", fill_then_wait)
    monkeypatch.setattr(foods_service, "insert_food", make_then_wait)
    monkeypatch.setattr(food_source, "lookup_barcode", lookup)


async def held_call(
    call: Call, client: Any, r: Round, calories: int, gate: Gate
) -> Any:
    HELD.set(gate)
    try:
        return await call(client, r, calories)
    finally:
        # A write that takes no rows must not strand the other one.
        gate.entered.set()


async def lock_waiters(watch: psycopg.AsyncConnection[Any]) -> int:
    cursor = await watch.execute(
        "select count(*) from pg_stat_activity "
        "where datname = current_database() and wait_event_type = 'Lock'"
    )
    row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


async def until_it_waits_or_finishes(
    watch: psycopg.AsyncConnection[Any], second: asyncio.Future[Any]
) -> None:
    """The second write has come as far as it can with the first one's rows held: it has
    finished, or Postgres says some backend waits for a lock (only it can)."""
    try:
        async with asyncio.timeout(HOW_LONG):
            while not second.done() and await lock_waiters(watch) == 0:  # noqa: ASYNC110 - Postgres has no event to wait for
                await asyncio.sleep(0.002)
    except TimeoutError:
        pytest.fail(f"the second write neither finished nor waited in {HOW_LONG} s")


async def race(
    watch: psycopg.AsyncConnection[Any],
    client: Any,
    r: Round,
    first: Call,
    second: Call,
) -> list[Any]:
    """``first`` runs until it holds its rows, ``second`` as far as it can, then both
    run on."""
    gate = Gate()
    started = asyncio.create_task(held_call(first, client, r, 111, gate))
    entered = asyncio.create_task(gate.entered.wait())
    await asyncio.wait([started, entered], return_when=asyncio.FIRST_COMPLETED)
    entered.cancel()
    queued = asyncio.ensure_future(second(client, r, 222))
    await until_it_waits_or_finishes(watch, queued)
    gate.release.set()
    return list(await asyncio.gather(started, queued))


async def macros_of(
    watch: psycopg.AsyncConnection[Any], r: Round, whose: str
) -> tuple[Any, ...] | None:
    """The four macros of the row ``whose`` numbers a write saves: a food by its name
    (a new one has no id yet), a short product by its id."""
    key = {
        "fresh": r.fresh_name,
        "food": r.food_name,
        "product": r.sprod,
        "usual": r.uprod,
    }[whose]
    cursor = await watch.execute(
        "select calories, protein_g, carbs_g, fat_g from public.foods "
        "where household_id = %s and (normalized_name = %s or id::text = %s) "
        "and archived_at is null",
        (HOUSEHOLD_ID, key, key),
    )
    return await cursor.fetchone()


async def race_pair(
    real: RealDb, monkeypatch: pytest.MonkeyPatch, first: str, second: str
) -> None:
    """``RACE_ROUNDS`` rounds of ``first`` against ``second``, with ``strict-macros``
    on. Neither answers a server error or a lost lock race, Postgres logs no
    deadlock, and the food ends with all four macros (a merge aside: it moves them)."""
    hold_the_first_write(monkeypatch)
    set_strict_macros(real, True)
    token = await create_session(OWNER_ID, None, None)
    async with (
        await psycopg.AsyncConnection.connect(real.owner_url, autocommit=True) as watch,
        served(auth_app(real), real) as client,
    ):
        client.cookies.set("nm_session", token)
        cursor = await watch.execute("show data_directory")
        row = await cursor.fetchone()
        assert row is not None
        log = Path(row[0]).parent / "postgres.log"
        logged_before = log.stat().st_size
        base = str(uuid.uuid4())
        await watch.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "calories, protein_g, carbs_g, fat_g, nutrition_source) values "
            "(%s, %s, 'food', 'race base', 'race base', 100, 1, 2, 3, 'manual')",
            (base, HOUSEHOLD_ID),
        )
        made = await client.post(
            f"{RECIPES}", json={"name": "Race", "yield_portions": 2}
        )
        assert made.status_code == 201, made.text
        recipe = made.json()["id"]
        line = await client.post(
            f"{RECIPES}/{recipe}/ingredients",
            json={"food_id": base, "amount": 100, "unit": "g"},
        )
        assert line.status_code == 201, line.text
        answered: Counter[tuple[str, int]] = Counter()
        for number, (ascending, first_first) in enumerate(RACE_ROUNDS):
            r = await Round.make(watch, recipe, line.json()["id"], ascending=ascending)
            names = (first, second) if first_first else (second, first)
            async with asyncio.timeout(90):
                answers = await race(
                    watch, client, r, WRITES[names[0]].call, WRITES[names[1]].call
                )
            for name, a in zip(names, answers, strict=True):
                answered[(name, a.status_code)] += 1
            faults = [f for a in answers for f in no_fault(a)]
            assert faults == [], (first, second, number, faults)
            carried = [
                (name, a)
                for name, a in zip(names, answers, strict=True)
                if WRITES[name].saves is not None and a.status_code in (200, 201)
            ]
            if len(carried) == 2 and "merge" not in names:
                # Both saved numbers for one food: the one that held it first has
                # them, and the second found them there and ignored its own. A new
                # name is made by whichever write gets to it first, which need not be
                # the one that was started first.
                whose = {WRITES[name].saves for name, _ in carried}
                if len(whose) == 1:
                    saved_by = whose.pop() or "food"
                    kept = (await macros_of(watch, r, saved_by)) or ()
                    allowed = [(111,), (222,)] if saved_by == "fresh" else [(111,)]
                    assert kept[:1] in allowed, (first, second, number, kept)
            if "merge" not in names:
                for name, _ in carried:
                    saved = await macros_of(watch, r, WRITES[name].saves or "food")
                    assert saved is not None, (first, second, number, name)
                    assert None not in saved, (first, second, number, name, saved)
        with log.open("rb") as handle:
            handle.seek(logged_before)
            deadlocks = (
                handle.read().decode(errors="replace").count("deadlock detected")
            )
        assert deadlocks == 0, (first, second, "Postgres detected a deadlock")
    # A race of calls that all fail answers nothing: each took effect in some round.
    for name in {first, second}:
        won = sum(
            n
            for (who, status), n in answered.items()
            if who == name and status in (200, 201, 204)
        )
        assert won > 0, (first, second, dict(answered))
