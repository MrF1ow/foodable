"""The real-schema fixtures of the kitchen tests, for the notices domain: the
household with its stores, fridge and foods, on which a fridge item makes a
condition."""

from tests.domains.kitchen.conftest import (
    fresh_flag_cache,
    kitchen,
    migrated_core_template,
    real_db,
    real_db_name,
    twins,
)

__all__ = [
    "fresh_flag_cache",
    "kitchen",
    "migrated_core_template",
    "real_db",
    "real_db_name",
    "twins",
]
