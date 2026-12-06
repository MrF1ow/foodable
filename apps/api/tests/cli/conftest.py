"""The real-schema fixtures of the core tests, for the operator commands, and a
catalog with every kind of duplicate the merge job plans or skips."""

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

__all__ = [
    "fresh_flag_cache",
    "migrated_core_template",
    "real_db",
    "real_db_name",
]


def food(n: int) -> str:
    return f"00000000-0000-4000-8000-0f00000000{n:02d}"


# (n, household, name, brand, default_unit, grams_per_each, calories, created_at)
FOODS = [
    (1, HOUSEHOLD_ID, "Brown rice", None, "g", None, None, "2026-01-01T08:00:00Z"),
    (2, HOUSEHOLD_ID, "Brown-rice", None, "g", None, 130, "2026-01-05T08:00:00Z"),
    (3, HOUSEHOLD_ID, "Rolled oats", None, "g", None, None, "2026-02-01T10:00:00Z"),
    (4, HOUSEHOLD_ID, "Rolled-oats", None, "g", 30, None, "2026-02-01T12:30:00.25Z"),
    (5, HOUSEHOLD_ID, "Whole milk", "Horizon", "g", None, 42, "2026-03-01T00:00:00Z"),
    (6, HOUSEHOLD_ID, "Whole-milk", "Horizon", "g", None, 60, "2026-03-02T00:00:00Z"),
    (7, HOUSEHOLD_ID, "Salted butter", None, "each", 10, None, "2026-04-01T00:00:00Z"),
    (
        8,
        HOUSEHOLD_ID,
        "Salted-butter",
        None,
        "each",
        12.5,
        None,
        "2026-04-02T00:00:00Z",
    ),
    (9, HOUSEHOLD_ID, 'Say "cheese"', None, "g", None, None, "2026-05-01T00:00:00Z"),
    (10, HOUSEHOLD_ID, 'Say-"cheese"', None, "g", None, None, "2026-05-01T00:00:00Z"),
    (11, HOUSEHOLD_ID, "Peanut butter", None, "g", None, None, "2026-06-01T00:00:00Z"),
    (12, HOUSEHOLD_ID, "Peanut-butter", None, "ml", None, None, "2026-06-02T00:00:00Z"),
    (13, HOUSEHOLD_ID, "Egg", None, "g", None, None, "2026-07-01T00:00:00Z"),
    (14, HOUSEHOLD_ID, "Eggs", None, "g", None, None, "2026-07-02T00:00:00Z"),
    (15, OTHER_HOUSEHOLD_ID, "Egg", None, "g", None, None, "2026-07-01T00:00:00Z"),
    (16, OTHER_HOUSEHOLD_ID, "Eggs", None, "g", None, None, "2026-07-02T00:00:00Z"),
]


def seed_duplicates(real: RealDb) -> None:
    seed_household(real)
    real.execute(
        "update public.households set plurals_same_food = (id = %s)",
        (OTHER_HOUSEHOLD_ID,),
    )
    for n, household, name, brand, unit, each, calories, created in FOODS:
        real.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "brand, default_unit, grams_per_each, calories, created_at) values "
            "(%s, %s, 'food', %s, lower(%s), %s, %s, %s, %s, %s)",
            (food(n), household, name, name, brand, unit, each, calories, created),
        )
    # Brown rice is named twice in a logged meal: two references to one.
    meal = "00000000-0000-4000-8000-0e0000000001"
    real.execute(
        "insert into public.meals (id, user_id, description) values (%s, %s, 'Rice')",
        (meal, OWNER_ID),
    )
    for _ in range(2):
        real.execute(
            "insert into public.meal_items (meal_id, user_id, household_id, food_id, "
            "label) values (%s, %s, %s, %s, 'Brown rice')",
            (meal, OWNER_ID, HOUSEHOLD_ID, food(1)),
        )
