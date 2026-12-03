"""The real-schema fixtures of the core tests, for the kitchen domain, and a kitchen
to work in: a fridge location, a store with three sections, and foods (eggs counted
by the each at 50 g, milk by the millilitre at 1.03 g, flour with no factors at all,
and kitchen roll, a supply)."""

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import psycopg
import pytest
from fastmcp import FastMCP
from psycopg import sql

from foodable_api.core import db
from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.db import Pools, run
from foodable_api.core.mcp import RecordedTool, SentAsRecorded
from foodable_api.domains.kitchen import repository as repo
from foodable_api.domains.kitchen import service, tools
from tests.core.conftest import (
    HOUSEHOLD_ID,
    OTHER_HOUSEHOLD_ID,
    OWNER_ID,
    RealDb,
    fresh_flag_cache,
    migrated_core_template,
    real_db,
    real_db_name,
    seed_household,
)
from tests.domains.household.conftest import _as  # pyright: ignore[reportPrivateUsage]
from tests.support.pg import APP_ROLE, TempPostgres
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
    name = f"kitchen_{uuid.uuid4().hex[:10]}"
    with pg.admin() as conn:
        conn.execute(
            sql.SQL("create database {} template {}").format(
                sql.Identifier(name), sql.Identifier(template)
            )
        )
    return name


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
            food = await service.foods.find_food_by_id(
                service.FoodsStore(tx), HOUSEHOLD_ID, food_id
            )
            if not service.ledger_matches_stock(items, movements, food):
                broken.append(food.name)
    return broken
