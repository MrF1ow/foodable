"""The real-schema fixtures of the kitchen tests (a household with foods, a fridge
and a store), for the /mcp gate and the planning tests."""

from tests.domains.kitchen.conftest import (
    fresh_flag_cache,
    kitchen,
    migrated_core_template,
    real_db,
    real_db_name,
)

__all__ = [
    "fresh_flag_cache",
    "kitchen",
    "migrated_core_template",
    "real_db",
    "real_db_name",
]
