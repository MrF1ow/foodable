"""The real-schema fixtures of the core tests, for the /mcp gate tests."""

from tests.core.conftest import (
    fresh_flag_cache,
    migrated_core_template,
    real_db,
    real_db_name,
)

__all__ = [
    "fresh_flag_cache",
    "migrated_core_template",
    "real_db",
    "real_db_name",
]
