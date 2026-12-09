"""The real-schema fixtures of the core tests, for the nutrition domain, and the
household's foods the meal tests log: eggs (per 100 g, 50 g each, fiber unknown),
milk (per 100 ml) and a food with no nutrition at all."""

from pathlib import Path
from typing import Any

import pytest

from tests.core.conftest import (
    HOUSEHOLD_ID,
    OWNER_ID,
    RealDb,
    fresh_flag_cache,
    migrated_core_template,
    real_db,
    real_db_name,
    seed_household,
)
from tests.support.ts_server import run_ts, user_actor

__all__ = [
    "fresh_flag_cache",
    "migrated_core_template",
    "real_db",
    "real_db_name",
]

EGGS = "00000000-0000-4000-8000-0f0000000001"
MILK = "00000000-0000-4000-8000-0f0000000002"
MYSTERY = "00000000-0000-4000-8000-0f0000000003"


def seed_foods(real: RealDb) -> None:
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "calories, protein_g, carbs_g, fat_g, fiber_g, sugar_g, grams_per_each, "
        "nutrition_basis, nutrition_source) values "
        "(%(eggs)s, %(h)s, 'food', 'Eggs', 'eggs', 143, 12.6, 0.7, 9.5, null, 0.4, "
        "50, '100g', 'manual'), "
        "(%(milk)s, %(h)s, 'food', 'Milk', 'milk', 64, 3.4, 4.8, 3.6, 0, 4.8, null, "
        "'100ml', 'manual'), "
        "(%(mystery)s, %(h)s, 'food', 'Mystery stew', 'mystery stew', null, null, "
        "null, null, null, null, null, null, null)",
        {"eggs": EGGS, "milk": MILK, "mystery": MYSTERY, "h": HOUSEHOLD_ID},
    )


@pytest.fixture
def seeded(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    seed_foods(real_db)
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
