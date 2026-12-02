"""The real-schema fixtures of the core tests, for the foods domain, a way to call
its tools as a given bearer, and a small seeded catalog."""

from typing import Any, cast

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
