"""The tools the api has ported, declared here and not read off the registry.

The parity replay (``tests/parity/test_parity.py``) runs the goldens of these tools
and skips the rest. Read off the registry, a tool that fell out of registration
would skip its goldens and leave the suite green; declared here, the replay fails
until the registry and this list agree. A change that ports a tool adds it here, in
its domain's line.

``EXPECTED_FAIL`` names recorded calls of a ported tool that cannot answer as
recorded yet, each with why. They are strict expected failures: the replay runs
them in order, the test is an expected failure while the call differs from its
golden, and fails once it matches, so the entry is removed then. Declared one by
one, so any other drift in that tool's goldens still fails.

``PARTLY_UNREPLAYED`` names recorded calls whose answer partly reads rows that
calls the replay skips wrote: only that part is masked, everything else is held to
the golden strictly.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

# Tools the api added after the TS recording: they have no golden, and the recorded
# tool-list checks (the five viewers' lists, the legacy ``tools/list``, the web's
# snapshot pins) leave them out. Each is pinned in its domain's ``test_tools.py``.
API_ONLY_TOOLS: frozenset[str] = frozenset(
    {"log_recipe_for_people", "add_missing_to_groceries"}
)

PORTED: frozenset[str] = frozenset(
    {
        # Profile
        "get_profile",
        "get_current_time",
        "set_timezone",
        "set_weight_unit",
        "set_widget_display",
        "set_alcohol_tracking",
        # Settings (the goldens file them under notices)
        "get_notification_settings",
        "set_notification_settings",
        # Water
        "log_water",
        "get_water",
        "delete_water",
        # Weight (get_weight_trends lands with insights)
        "log_weight",
        "get_weight",
        "update_weight",
        "delete_weight",
        # Rules
        "get_household_rules",
        "set_household_rules",
        # Household (adding people, roles, ownership, removal and the bot
        # token have no tool: they are app routes)
        "list_members",
        "get_household_config",
        "update_household_config",
        "delete_account",
        # Foods
        "search_food",
        "get_food",
        "convert_quantity",
        "upsert_food",
        "merge_foods",
        "link_product",
        "set_usual_product",
        "lookup_barcode",
        "remove_usual",
        "list_usuals",
        "rate_product",
        # Nutrition (meals, import, reads; get_weight_trends needs goals and
        # insights)
        "log_meal",
        "start_meal_import",
        "bulk_import_meals",
        "get_meals",
        "search_meals",
        "get_nutrition_summary",
        "delete_meal",
        "update_meal",
        "get_trends",
        "get_meal_patterns",
        "get_weight_trends",
        # Goals
        "set_nutrition_goals",
        "get_goal_progress",
        # Kitchen (fridge, the stock ledger, grocery lines, stores)
        "get_fridge",
        "add_fridge_location",
        "delete_fridge_location",
        "add_fridge_item",
        "update_fridge_item",
        "delete_fridge_item",
        "list_expiring",
        "eat_fridge_item",
        "discard_fridge_item",
        "move_fridge_items",
        "delete_fridge_items",
        "list_grocery_lines",
        "add_grocery_line",
        "check_grocery_line",
        "delete_grocery_line",
        "clear_checked_grocery_lines",
        "put_away_grocery_lines",
        "clear_grocery_list",
        "move_grocery_lines",
        "update_grocery_line",
        "delete_grocery_lines",
        "list_stores",
        "create_store",
        "update_store",
        "delete_store",
        "reorder_stores",
        "set_store_sections",
        # Recipes (recipes, ingredients, versions, imports and drafts, the
        # cooking, sharing)
        "add_recipe_to_grocery",
        "create_share_link",
        "list_share_links",
        "revoke_share_link",
        "import_shared_recipe",
        "cook_recipe",
        "create_recipe",
        "log_recipe_portion",
        "get_recipe",
        "import_recipe_from_text",
        "import_recipe_from_url",
        "save_recipe",
        "verify_recipe",
        "list_recipes",
        "update_recipe",
        "delete_recipe",
        "discard_recipe_draft",
        "add_recipe_ingredient",
        "update_recipe_ingredient",
        "remove_recipe_ingredient",
        "reorder_recipe_ingredients",
        "set_recipe_portion",
        "set_recipe_variant",
        "clear_recipe_variant",
        # Notices
        "list_notices",
        "dismiss_notice",
        "snooze_notice",
        "mark_notices_read",
        # Export
        "export_all_data",
        # The household digest
        "get_household_digest",
    }
)

EXPECTED_FAIL: dict[str, str] = {
    # The TS server let an agent delete its person's account with every switch Off;
    # the api refuses it unless both delete switches are On (nothing can undo it).
    "delete_account#2": (
        "delete_account needs both agent delete switches On; the member's is Off"
    ),
}


@dataclass(frozen=True, slots=True)
class Unreplayed:
    """A recorded call whose answer partly reads what calls the replay skips
    wrote. ``mask`` drops exactly that part, from the replay's outcome and the
    golden's alike: the rest is compared strictly, and the whole call is a strict
    expected failure until it answers as recorded (then the entry goes)."""

    reason: str
    mask: Callable[[Any], Any]


# The recipes port cleared get_meals#6 and log_meal#9: log_recipe_portion now replays.
PARTLY_UNREPLAYED: dict[str, Unreplayed] = {}
