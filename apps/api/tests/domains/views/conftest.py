"""The real-schema fixtures of the core tests, for the views domain."""

import pytest

from tests.core.conftest import (
    RealDb,
    fresh_flag_cache,
    migrated_core_template,
    real_db,
    real_db_name,
    seed_household,
)
from tests.domains.kitchen.conftest import kitchen

__all__ = [
    "fresh_flag_cache",
    "kitchen",
    "migrated_core_template",
    "real_db",
    "real_db_name",
]


@pytest.fixture
def seeded(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    return real_db
