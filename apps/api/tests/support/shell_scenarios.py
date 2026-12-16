"""Households the shell is read on: each seeds one situation on top of the kitchen
(``tests/domains/kitchen/conftest.py``), so a shell read has notices, a bell or a
picture to carry. Shared by the shell's read tests."""

from collections.abc import Callable

from tests.core.conftest import (
    HOUSEHOLD_ID,
    MEMBER_ID,
    OTHER_HOUSEHOLD_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
)
from tests.domains.kitchen.conftest import (
    EGGS,
    FLOUR,
    FOREIGN_FOOD,
    FRIDGE,
    MILK,
    OTHER_FRIDGE,
    OTHER_SECTION,
    STORE,
)

Seed = Callable[[RealDb], None]

ITEM_SOON = "00000000-0000-4000-8000-0c0000000001"
ITEM_PAST = "00000000-0000-4000-8000-0c0000000002"
EGG_TWIN = "00000000-0000-4000-8000-060000000005"
RECIPE = "00000000-0000-4000-8000-0d0000000001"
RECIPE_LINE = "00000000-0000-4000-8000-0d0000000002"
LINE = "00000000-0000-4000-8000-0a0000000001"
PLANNED_MEAL = "00000000-0000-4000-8000-0e0000000001"
THEIR_ITEM = "00000000-0000-4000-8000-0c0000000009"


def nothing_to_say(_real: RealDb) -> None:
    """A kitchen with no condition: the shell is its chrome alone."""


def fridge_expires(real: RealDb) -> None:
    real.execute(
        "insert into public.fridge_items (id, household_id, location_id, kind, "
        "display_name, amount, unit, food_id, expires_on) values "
        "(%s, %s, %s, 'food', 'Milk', 500, 'ml', %s, '2026-12-02'), "
        "(%s, %s, %s, 'food', 'Eggs', 6, 'each', %s, '2026-11-20')",
        (ITEM_SOON, HOUSEHOLD_ID, FRIDGE, MILK, ITEM_PAST, HOUSEHOLD_ID, FRIDGE, EGGS),
    )


def weigh_in_overdue(real: RealDb) -> None:
    real.execute(
        "insert into public.weight_log (user_id, weight_g, logged_at) "
        "values (%s, 70000, now() - interval '10 days')",
        (MEMBER_ID,),
    )


def twin_foods(real: RealDb) -> None:
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, grams_per_each) values (%s, %s, 'food', 'Egg', 'egg', "
        "'each', 50)",
        (EGG_TWIN, HOUSEHOLD_ID),
    )


def recipe_with_a_bare_food_line(real: RealDb) -> None:
    real.execute(
        "insert into public.recipes (id, household_id, creator_id, name, "
        "yield_portions, verification) values (%s, %s, %s, 'Pilaf', 4, 'verified')",
        (RECIPE, HOUSEHOLD_ID, OWNER_ID),
    )
    real.execute(
        "insert into public.recipe_ingredients (id, household_id, recipe_id, kind, "
        "display_name, amount, unit, food_id) values "
        "(%s, %s, %s, 'food', 'Flour', 200, 'g', %s)",
        (RECIPE_LINE, HOUSEHOLD_ID, RECIPE, FLOUR),
    )


def a_recipe_meal_planned_with_nothing_in_the_fridge(real: RealDb) -> None:
    recipe_with_a_bare_food_line(real)
    real.execute(
        "insert into public.meals (id, user_id, description, logged_at, calories, "
        "idempotency_key) values (%s, %s, 'Pilaf', '2026-12-01T18:00:00Z', 0, 'plan-1')",
        (PLANNED_MEAL, MEMBER_ID),
    )
    real.execute(
        "insert into public.meal_items (meal_id, user_id, household_id, recipe_id, "
        "label, portions, sort_order) values (%s, %s, %s, %s, 'Pilaf', 2, 0)",
        (PLANNED_MEAL, MEMBER_ID, HOUSEHOLD_ID, RECIPE),
    )


def grocery_line_for_food_in_the_fridge(real: RealDb) -> None:
    fridge_expires(real)
    real.execute(
        "insert into public.grocery_lines (id, household_id, store_id, section_id, "
        "kind, display_name, amount, unit, food_id) values "
        "(%s, %s, %s, %s, 'food', 'Flour', 1, 'kg', %s)",
        (LINE, HOUSEHOLD_ID, STORE, OTHER_SECTION, FLOUR),
    )


def a_dismissed_notice(real: RealDb) -> None:
    fridge_expires(real)
    real.execute(
        "insert into public.notice_dismissals (household_id, code, subject_kind, "
        "subject_id, related_key, dismissed_by) values (%s, 'fridge.expiring', "
        "'fridge_item', %s, '', %s)",
        (HOUSEHOLD_ID, ITEM_SOON, OWNER_ID),
    )


def a_picture(real: RealDb) -> None:
    real.execute(
        "insert into public.member_avatars (household_id, user_id, content_type, "
        "bytes, updated_at) values (%s, %s, 'image/png', '\\x89'::bytea, "
        "'2026-11-01T00:00:00Z')",
        (HOUSEHOLD_ID, OWNER_ID),
    )


def an_allergic_member(real: RealDb) -> None:
    fridge_expires(real)
    an_allergic_member_row(real)


def an_allergic_member_row(real: RealDb) -> None:
    real.execute(
        "insert into public.member_allergens (household_id, user_id, allergen) "
        "values (%s, %s, 'milk')",
        (HOUSEHOLD_ID, MEMBER_ID),
    )


def everything_at_once(real: RealDb) -> None:
    grocery_line_for_food_in_the_fridge(real)
    weigh_in_overdue(real)
    twin_foods(real)
    a_recipe_meal_planned_with_nothing_in_the_fridge(real)
    a_picture(real)
    an_allergic_member_row(real)
    real.execute(
        "insert into public.notice_dismissals (household_id, code, subject_kind, "
        "subject_id, related_key, dismissed_by) values (%s, 'fridge.expiring', "
        "'fridge_item', %s, '', %s)",
        (HOUSEHOLD_ID, ITEM_SOON, OWNER_ID),
    )


def another_household_with_notices(real: RealDb) -> None:
    """The household next door has an expiring item and a picture of its own: none
    of it may reach the first one's shell."""
    real.execute(
        "insert into public.fridge_items (id, household_id, location_id, kind, "
        "display_name, amount, unit, food_id, expires_on) values "
        "(%s, %s, %s, 'food', 'Their eggs', 6, 'each', %s, '2026-11-20')",
        (THEIR_ITEM, OTHER_HOUSEHOLD_ID, OTHER_FRIDGE, FOREIGN_FOOD),
    )
    real.execute(
        "insert into public.member_avatars (household_id, user_id, content_type, "
        "bytes, updated_at) values (%s, %s, 'image/png', '\\x89'::bytea, "
        "'2026-11-01T00:00:00Z')",
        (OTHER_HOUSEHOLD_ID, OTHER_OWNER_ID),
    )


SCENARIOS: dict[str, Seed] = {
    "nothing_to_say": nothing_to_say,
    "fridge_expires": fridge_expires,
    "weigh_in_overdue": weigh_in_overdue,
    "twin_foods": twin_foods,
    "recipe_with_a_bare_food_line": recipe_with_a_bare_food_line,
    "a_recipe_meal_planned_with_nothing_in_the_fridge": (
        a_recipe_meal_planned_with_nothing_in_the_fridge
    ),
    "grocery_line_for_food_in_the_fridge": grocery_line_for_food_in_the_fridge,
    "a_dismissed_notice": a_dismissed_notice,
    "a_picture": a_picture,
    "an_allergic_member": an_allergic_member,
    "everything_at_once": everything_at_once,
    "another_household_with_notices": another_household_with_notices,
}
