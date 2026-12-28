"""The real-schema fixtures of the core tests, for the foods domain, a way to call
its tools as a given bearer, and a small seeded catalog."""

import json
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, LiteralString, cast

import psycopg
import pytest
from fastmcp import FastMCP

from foodable_api.core.actor import HouseholdActor, UserActor
from foodable_api.core.mcp import RecordedTool, SentAsRecorded
from foodable_api.domains.foods import tools
from tests.core.conftest import (
    HOUSEHOLD_ID,
    OTHER_HOUSEHOLD_ID,
    RealDb,
    fresh_flag_cache,
    migrated_core_template,
    real_db,
    real_db_name,
    seed_household,
)
from tests.domains.household.conftest import _as  # pyright: ignore[reportPrivateUsage]

__all__ = [
    "call_tool",
    "fresh_flag_cache",
    "migrated_core_template",
    "real_db",
    "real_db_name",
]

EGGS = "00000000-0000-4000-8000-0f0000000001"
KIRKLAND = "00000000-0000-4000-8000-0f0000000002"
LARGE_EGGS = "00000000-0000-4000-8000-0f0000000003"
MILK = "00000000-0000-4000-8000-0f0000000004"
ELSEWHERE = "00000000-0000-4000-8000-0f0000000009"
COLA = (
    "5449000000996"  # the OFF fixture (tests/fixtures/off/product-5449000000996.json)
)


HELD_OATS = "00000000-0000-4000-8000-0f0000000011"
HELD_QUAKER = "00000000-0000-4000-8000-0f0000000012"
HELD_EGGS = "00000000-0000-4000-8000-0f0000000013"
HELD_CREAM = "00000000-0000-4000-8000-0f0000000014"
HELD_HALF = "00000000-0000-4000-8000-0f0000000015"
HELD_BARE = "00000000-0000-4000-8000-0f0000000016"
HELD_FOIL = "00000000-0000-4000-8000-0f0000000017"
EGG_CODE = "0123456789012"
CREAM_CODE = "0123456789029"
CHEESE = "00000000-0000-4000-8000-0f0000000021"
TILLAMOOK = "00000000-0000-4000-8000-0f0000000022"
CHEDDAR = "00000000-0000-4000-8000-0f0000000023"
CHEESE_STORE = "00000000-0000-4000-8000-0f0000000024"

# A pack of eggs as OFF stores it: per 100 g and per egg (the serving).
EGG_OFF = {
    "product_name": "Free Range Eggs",
    "brands": "Happy Hens",
    "serving_size": "1 egg (50 g)",
    "serving_quantity": 50,
    "serving_quantity_unit": "g",
    "nutrition_data_per": "serving",
    "nutriments": {
        "energy-kcal_100g": 143,
        "energy-kcal_serving": 71.5,
        "proteins_100g": 12.6,
        "proteins_serving": 6.3,
        "carbohydrates_100g": 0.7,
        "carbohydrates_serving": 0.35,
        "fat_100g": 9.5,
        "fat_serving": 4.75,
    },
}
CREAM_OFF = {
    "product_name": "Half & Half",
    "serving_size": "1 portion (30 ml)",
    "serving_quantity": 30,
    "serving_quantity_unit": "ml",
    "nutrition_data_per": "100ml",
    "nutriments": {
        "energy-kcal_100g": 133.33,
        "proteins_100g": 3.33,
        "carbohydrates_100g": 3.33,
        "fat_100g": 10,
    },
}
PER_SERVING_OFF = {
    "product_name": "Snack bar",
    "serving_size": "1 bar (40 g)",
    "serving_quantity": 40,
    "serving_quantity_unit": "g",
    "nutrition_data_per": "serving",
    "nutriments": {
        "energy-kcal_serving": 150,
        "proteins_serving": 5,
        "carbohydrates_serving": 20,
        "fat_serving": 6,
    },
}


async def call_tool(
    actor: UserActor | HouseholdActor, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """The tool's ``tools/call`` result, as the bearer ``actor`` calls it."""
    mcp = FastMCP("foods")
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


def seed_fallbacks(real: RealDb) -> None:
    """Foods held by a stored fallback, and the ones that are not: Oats (no numbers,
    a household product as fallback), Farm Eggs and Cream (an Open Food Facts
    fallback kept on the food), Half Filled (three macros, no fallback), Bare (no
    numbers, no fallback) and Foil, a supply."""
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "calories, protein_g, carbs_g, fat_g, nutrition_source, generic_food_id) "
        "values "
        "(%(oats)s, %(h)s, 'food', 'Oats', 'oats', null, null, null, null, null, "
        "null), "
        "(%(quaker)s, %(h)s, 'food', 'Quaker Oats', 'quaker oats', 379, 13, 68, 6.5, "
        "'manual', %(oats)s), "
        "(%(farm)s, %(h)s, 'food', 'Farm Eggs', 'farm eggs', null, null, null, null, "
        "null, null), "
        "(%(cream)s, %(h)s, 'food', 'Cream', 'cream', null, null, null, null, "
        "null, null), "
        "(%(half)s, %(h)s, 'food', 'Half Filled', 'half filled', 100, 5, 20, null, "
        "'manual', null), "
        "(%(bare)s, %(h)s, 'food', 'Bare', 'bare', null, null, null, null, null, "
        "null)",
        {
            "oats": HELD_OATS,
            "quaker": HELD_QUAKER,
            "farm": HELD_EGGS,
            "cream": HELD_CREAM,
            "half": HELD_HALF,
            "bare": HELD_BARE,
            "h": HOUSEHOLD_ID,
        },
    )
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name) "
        "values (%s, %s, 'supply', 'Foil', 'foil')",
        (HELD_FOIL, HOUSEHOLD_ID),
    )
    real.execute(
        "update public.foods set fallback_product_id = %s where id = %s",
        (HELD_QUAKER, HELD_OATS),
    )
    for food, code, document in (
        (HELD_EGGS, EGG_CODE, EGG_OFF),
        (HELD_CREAM, CREAM_CODE, CREAM_OFF),
    ):
        real.execute(
            "update public.foods set fallback_off_code = %s, "
            "fallback_off = %s::jsonb where id = %s",
            (code, json.dumps(document), food),
        )


def seed_usual_beside_a_fallback(real: RealDb) -> None:
    """Cheese: three macros of its own (so no custom numbers) and a usual product,
    Tillamook, that has no nutrients, weighs 20 g an item, has a store and a usual
    amount; and a fallback product, Cheddar Block, with all four macros, 50 g an item
    and a good score. The usual and the fallback each weigh an item differently."""
    real.execute(
        "insert into public.grocery_stores (id, household_id, name, sort_order) "
        "values (%s, %s, 'Costco', 0)",
        (CHEESE_STORE, HOUSEHOLD_ID),
    )
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "calories, protein_g, carbs_g, nutrition_source) "
        "values (%s, %s, 'food', 'Cheese', 'cheese', 300, 20, 1, 'manual')",
        (CHEESE, HOUSEHOLD_ID),
    )
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "generic_food_id, grams_per_each, usual_store_id, usual_amount, usual_unit) "
        "values (%s, %s, 'food', 'Tillamook Cheese', 'tillamook cheese', %s, 20, "
        "%s, 2, 'each')",
        (TILLAMOOK, HOUSEHOLD_ID, CHEESE, CHEESE_STORE),
    )
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "generic_food_id, grams_per_each, calories, protein_g, carbs_g, fat_g, "
        "nutrition_source, nutriscore_grade, nova_group, additives_tags, "
        "off_quality_fetched_at) "
        "values (%s, %s, 'food', 'Cheddar Block', 'cheddar block', %s, 50, 410, 25, "
        "1.3, 33, 'manual', 'a', 1, '{}', now())",
        (CHEDDAR, HOUSEHOLD_ID, CHEESE),
    )
    real.execute(
        "update public.foods set usual_product_id = %s, fallback_product_id = %s "
        "where id = %s",
        (TILLAMOOK, CHEDDAR, CHEESE),
    )


def seed_catalog(real: RealDb) -> None:
    """Eggs with a usual product (Kirkland), a stray Large Eggs, Milk, and a food of
    the other household."""
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "calories, protein_g, grams_per_each, nutrition_source, generic_food_id) "
        "values "
        "(%(eggs)s, %(h)s, 'food', 'Eggs', 'eggs', 143, 12.6, 50, 'manual', null), "
        "(%(kirk)s, %(h)s, 'food', 'Kirkland Large Eggs', 'kirkland large eggs', "
        "150, 13, 50, 'manual', %(eggs)s), "
        "(%(large)s, %(h)s, 'food', 'Large Eggs', 'large eggs', null, null, null, "
        "null, null), "
        "(%(milk)s, %(h)s, 'food', 'Milk', 'milk', 64, 3.4, null, 'manual', null), "
        "(%(else)s, %(o)s, 'food', 'Rice', 'rice', 130, 2.7, null, 'manual', null)",
        {
            "eggs": EGGS,
            "kirk": KIRKLAND,
            "large": LARGE_EGGS,
            "milk": MILK,
            "else": ELSEWHERE,
            "h": HOUSEHOLD_ID,
            "o": OTHER_HOUSEHOLD_ID,
        },
    )
    real.execute(
        "update public.foods set usual_product_id = %s where id = %s", (KIRKLAND, EGGS)
    )


@pytest.fixture
def seeded(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    seed_catalog(real_db)
    return real_db


@pytest.fixture
def held(seeded: RealDb) -> RealDb:
    """``seeded`` plus the foods a stored fallback holds (``seed_fallbacks``)."""
    seed_fallbacks(seeded)
    return seeded


@pytest.fixture
def cheese(held: RealDb) -> RealDb:
    """``held`` plus a food whose usual product has no nutrients and which has a
    stored fallback (``seed_usual_beside_a_fallback``)."""
    seed_usual_beside_a_fallback(held)
    return held


@contextmanager
def recorded_statements() -> Generator[list[str]]:
    """The text of each statement the driver is asked to run inside the block."""
    seen: list[str] = []
    original = getattr(psycopg.AsyncConnection, "execute")  # noqa: B009

    def record(self: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(query if isinstance(query, str) else query.as_string())
        return original(self, query, *args, **kwargs)

    setattr(psycopg.AsyncConnection, "execute", record)  # noqa: B010
    try:
        yield seen
    finally:
        setattr(psycopg.AsyncConnection, "execute", original)  # noqa: B010


def seed_import_copy(
    real: RealDb,
    products: Mapping[str, Sequence[tuple[str, str]]],
    *,
    whole: bool = True,
) -> None:
    """A copy of Open Food Facts a recipe import can read: for each ingredient
    (``{"en:basil": [(code, product name), ...]}``) its rows, each with four macros
    and an energy near the others', so the row named closest to a food is the pick; the
    ingredients as the sync reads the taxonomy file (so a food named for one is matched
    to it); and the sync's state, whole (ready, of the version and region the sync is
    set to, the first match done) or, with ``whole`` off, the first match not done."""
    from foodable_api.core import off_sync

    body: dict[str, object] = {
        f"en:filler-{n}": {"name": {"en": f"filler {n}"}, "parents": []}
        for n in range(off_sync.MIN_TAXONOMY_ENTRIES)
    }
    for concept_id in products:
        label = concept_id.removeprefix("en:").replace("-", " ").capitalize()
        body[concept_id] = {"name": {"en": label}, "parents": []}
    parsed = [
        c
        for c in off_sync.parse_taxonomy(json.dumps(body).encode())
        if not c.id.startswith("en:filler-")
    ]
    real.execute("delete from public.off_concepts")
    for c in parsed:
        real.execute(
            "insert into public.off_concepts (id, name_en, folded, folded_slug, parents) "
            "values (%s, %s, %s, %s, '{}')",
            (c.id, c.name_en, c.folded, c.folded_slug),
        )
    real.execute("truncate public.off_products, public.off_import_seen")
    for concept_id, rows in products.items():
        for index, (code, name) in enumerate(rows):
            document = {
                "product_name": name,
                "nutriments": {
                    "energy-kcal_100g": 400 + 5 * index,
                    "proteins_100g": 10,
                    "carbohydrates_100g": 20,
                    "fat_100g": 5,
                },
            }
            real.execute(
                "insert into public.off_products "
                "(code, product, last_modified_t, concept) values (%s, %s::jsonb, 1, %s)",
                (code, json.dumps(document), concept_id),
            )
    real.execute(
        "insert into public.off_sync_state "
        "(id, region, ready, kept_version, concepts_assigned_at, row_count) "
        "values (1, %s, true, %s, case when %s then now() end, %s) "
        "on conflict (id) do update set region = excluded.region, ready = true, "
        "kept_version = excluded.kept_version, "
        "concepts_assigned_at = excluded.concepts_assigned_at, "
        "row_count = excluded.row_count",
        (
            off_sync.current_region(),
            off_sync.KEPT_VERSION,
            whole,
            sum(len(rows) for rows in products.values()),
        ),
    )


# Each of these takes one part away from "the copy is whole now" (the first match has
# finished, the copy is ready, of the version and the region the sync is set to, and
# the sync has a state): no recipe import reads a copy short of one.
COPY_NOT_WHOLE = {
    "the first match has not finished": (
        "update public.off_sync_state set concepts_assigned_at = null"
    ),
    "the copy is not ready": "update public.off_sync_state set ready = false",
    "a rewrite is owed": (
        "update public.off_sync_state set kept_version = kept_version - 1"
    ),
    "the region changed": (
        "update public.off_sync_state set region = region || '-elsewhere'"
    ),
    "the sync has no state": "delete from public.off_sync_state",
}


def set_strict_macros(real: RealDb, on: bool, household_id: str = HOUSEHOLD_ID) -> None:
    """``strict-macros`` on or off for a household (the owner's row), and this
    process's cached flag values forgotten."""
    from foodable_api.core.flags import CACHE

    real.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, 'strict-macros', %s::jsonb) on conflict (household_id, name) "
        "do update set value = excluded.value",
        (household_id, "true" if on else "false"),
    )
    CACHE.invalidate()


def seed_macro_foods(real: RealDb) -> dict[str, str]:
    """Foods for the macro checks, by name: Rice (all four macros), Salt-free
    Salt (a supply), Dry Pasta (calories only), Tea (nothing), Oat Milk (three macros
    of its own and a usual product, Alpro, that has only calories), Honey (a usual
    product, Local Honey, with all four) and Bread (all four typed, a usual product
    with only calories that hides them)."""
    ids = {
        "rice": "00000000-0000-4000-8000-0e0000000001",
        "salt": "00000000-0000-4000-8000-0e0000000002",
        "pasta": "00000000-0000-4000-8000-0e0000000003",
        "tea": "00000000-0000-4000-8000-0e0000000004",
        "oat_milk": "00000000-0000-4000-8000-0e0000000005",
        "alpro": "00000000-0000-4000-8000-0e0000000006",
        "honey": "00000000-0000-4000-8000-0e0000000007",
        "local_honey": "00000000-0000-4000-8000-0e0000000008",
        "bread": "00000000-0000-4000-8000-0e0000000009",
        "bread_usual": "00000000-0000-4000-8000-0e000000000a",
    }
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "calories, protein_g, carbs_g, fat_g, nutrition_source, generic_food_id) "
        "values "
        "(%(rice)s, %(h)s, 'food', 'Rice', 'rice', 130, 2.7, 28, 0.3, 'manual', null), "
        "(%(salt)s, %(h)s, 'supply', 'Salt-free Salt', 'salt-free salt', "
        "null, null, null, null, null, null), "
        "(%(pasta)s, %(h)s, 'food', 'Dry Pasta', 'dry pasta', 350, null, null, null, "
        "'manual', null), "
        "(%(tea)s, %(h)s, 'food', 'Tea', 'tea', null, null, null, null, null, null), "
        "(%(oat_milk)s, %(h)s, 'food', 'Oat Milk', 'oat milk', 45, 1, 6, null, "
        "'manual', null), "
        "(%(alpro)s, %(h)s, 'food', 'Alpro', 'alpro', 50, null, null, null, "
        "'manual', %(oat_milk)s), "
        "(%(honey)s, %(h)s, 'food', 'Honey', 'honey', null, null, null, null, "
        "null, null), "
        "(%(local_honey)s, %(h)s, 'food', 'Local Honey', 'local honey', 304, 0.3, "
        "82, 0, 'manual', %(honey)s), "
        "(%(bread)s, %(h)s, 'food', 'Bread', 'bread', 265, 9, 49, 3.2, 'manual', "
        "null), "
        "(%(bread_usual)s, %(h)s, 'food', 'Sourdough', 'sourdough', 260, null, null, "
        "null, 'manual', %(bread)s)",
        {**ids, "h": HOUSEHOLD_ID},
    )
    real.execute(
        "update public.foods set usual_product_id = %s where id = %s",
        (ids["alpro"], ids["oat_milk"]),
    )
    real.execute(
        "update public.foods set usual_product_id = %s where id = %s",
        (ids["local_honey"], ids["honey"]),
    )
    real.execute(
        "update public.foods set usual_product_id = %s where id = %s",
        (ids["bread_usual"], ids["bread"]),
    )
    return ids


# What a request writes about itself, whatever it asked for: the person's last visit
# and session, and the tool call's analytics row.
REQUEST_BOOKKEEPING = frozenset({"users", "site_sessions", "tool_analytics"})


def table_state(real: RealDb) -> dict[str, tuple[int, str]]:
    """Every table of the household's schema as a row count and a digest of its rows,
    but for what a request writes about itself (``REQUEST_BOOKKEEPING``): two reads
    that are equal mean the write changed nothing, in any table. Every table is read
    over one connection: a connection each left thousands of sockets waiting to close
    over a full run, and used up the ports of the machine."""
    state: dict[str, tuple[int, str]] = {}
    with psycopg.connect(real.owner_url, autocommit=True) as conn:
        names = [
            str(row[0])
            for row in conn.execute(
                "select table_name from information_schema.tables "
                "where table_schema = 'public' and table_type = 'BASE TABLE' "
                "order by 1"
            ).fetchall()
            if str(row[0]) not in REQUEST_BOOKKEEPING
        ]
        for name in names:
            found = conn.execute(
                cast(
                    "LiteralString",
                    f"select count(*)::int, coalesce(md5(string_agg(t::text, '' "  # noqa: S608
                    f"order by t::text)), '') from public.\"{name}\" t",
                )
            ).fetchone()
            assert found is not None
            state[name] = (int(found[0]), str(found[1]))
    return state
