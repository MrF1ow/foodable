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
    "NEEDS_MACROS_LINE",
    "fresh_flag_cache",
    "kitchen",
    "migrated_core_template",
    "real_db",
    "real_db_name",
]


# The one line the server instructions gained after the TypeScript recording: it ends
# them, in a paragraph of its own, so the first 4096 characters (what some clients
# keep) are the recording's.
NEEDS_MACROS_LINE = (
    "When a write answers needs_macros, ask the person for the missing calories, "
    "protein, carbs and fat, save them with upsert_food as the error says (by the "
    "food_id it names, or by name for a new food), then try the same write again, "
    "naming a new food by its food_id."
)


def with_the_needs_macros_line(recorded: str) -> str:
    """The recorded instructions with the line added at the end."""
    return f"{recorded}\n\n{NEEDS_MACROS_LINE}"
