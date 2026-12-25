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

``DELIBERATE_CHANGES`` names recorded calls whose answer the api now changes on
purpose (a later change of the api moves rows or figures the TS server left alone,
and the recording cannot show it), each with why and the exact ``Edit``s that turn
the recorded answer into the one the api gives: the replay applies them to the
recording in memory, then compares everything strictly, so a figure other than the
declared one is red like any other drift. An edit names the value the recording
holds where it applies (a substring of a recorded text, or ``MISSING`` for a key it
does not have) and fails the run when it holds anything else. The golden files are
never edited. An entry whose edits no longer match what the api answers goes red,
and is removed.
"""

import copy
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, cast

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

EXPECTED_FAIL: dict[str, str] = {}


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


class _Missing:
    def __repr__(self) -> str:
        return "MISSING"


MISSING: Any = _Missing()
"""The ``old`` of an ``Edit`` that adds a key the recording does not have."""


@dataclass(frozen=True, slots=True)
class Edit:
    """One change to a recorded call's ``{"outcome": ..., "rows": ...}``.

    ``where`` is the path to the value (dict keys and list indexes). ``old`` is what
    the recording holds there: the whole value, or for a recorded text a substring
    of it that occurs exactly once (``new`` replaces it), or ``MISSING`` when the key
    is not there (``new`` is added under it)."""

    where: tuple[str | int, ...]
    old: Any
    new: Any


@dataclass(frozen=True, slots=True)
class DeliberateChange:
    """A recorded call whose answer the api changes on purpose: ``reason`` says why,
    ``edits`` are everything that differs from the recording, in order."""

    reason: str
    edits: tuple[Edit, ...]


# The usual product a food is given changes what the food reads, so the food items of
# meals dated today or later follow it (the TS server never rewrote a meal): the
# replay's meal 0c..01 and its one item 0d..01 take the product's numbers.
ITEM_OF_THE_MEAL = "00000000-0000-4000-8000-0d0000000001"
MEAL_OF_THE_ITEM = "00000000-0000-4000-8000-0c0000000001"

DELIBERATE_CHANGES: dict[str, DeliberateChange] = {
    "set_usual_product#3": DeliberateChange(
        "the usual product it sets changes what Eggs read, so the item of the meal "
        "that holds Eggs (planned for today or later) follows it: 215 kcal and 1.1 g "
        "of carbs become 214.5 and 1, and the meal's carbs 30 become 29.9",
        (
            Edit(
                ("rows", "meal_items"),
                MISSING,
                {
                    "updated": [
                        {
                            "changes": {
                                "calories": [215, 214.5],
                                "carbs_g": [1.1, 1],
                            },
                            "key": ITEM_OF_THE_MEAL,
                        }
                    ]
                },
            ),
            Edit(
                ("rows", "meals"),
                MISSING,
                {
                    "updated": [
                        {"changes": {"carbs_g": [30, 29.9]}, "key": MEAL_OF_THE_ITEM}
                    ]
                },
            ),
        ),
    ),
    "log_recipe_portion#8": DeliberateChange(
        "the day it reports holds the meal that set_usual_product#3 moves (its item "
        "follows the usual product): that meal's carbs 30 read 29.9, so the day's "
        "carbs read 315.1 where the recording has 315.2 (the text's line, its "
        "overshoot 65.2 g that follows from it, and the totals)",
        (
            Edit(
                ("outcome", "result", "content", 0, "text"),
                "Carbs: 315.2 / 250g (126%, 65.2g over)",
                "Carbs: 315.1 / 250g (126%, 65.1g over)",
            ),
            Edit(
                ("outcome", "result", "structuredContent", "meals", 1, "carbs_g"),
                30,
                29.9,
            ),
            Edit(
                ("outcome", "result", "structuredContent", "totals", "carbs_g"),
                315.2,
                315.1,
            ),
        ),
    ),
}


def apply_edits(
    call_id: str,
    recorded: Mapping[str, Any],
    changes: Mapping[str, DeliberateChange] = DELIBERATE_CHANGES,
) -> dict[str, Any]:
    """A copy of a call's recording (``{"outcome": ..., "rows": ...}``) with its
    deliberate change applied, or the recording as it is when it has none. An edit
    whose ``old`` is not what the recording holds raises ``AssertionError``."""
    out = copy.deepcopy(dict(recorded))
    change = changes.get(call_id)
    if change is None:
        return out
    for edit in change.edits:
        _apply(call_id, out, edit)
    return out


def _apply(call_id: str, recorded: dict[str, Any], edit: Edit) -> None:
    *parents, last = edit.where
    holder: Any = recorded
    for step in parents:
        try:
            holder = holder[step]
        except KeyError, IndexError, TypeError:
            raise AssertionError(
                f"{call_id}: the recording has nothing at {edit.where}"
            ) from None
    if edit.old is MISSING:
        if not isinstance(holder, dict) or last in cast("dict[Any, Any]", holder):
            raise AssertionError(
                f"{call_id}: the recording already has a value at {edit.where}"
            )
        holder[last] = copy.deepcopy(edit.new)
        return
    try:
        held = holder[last]
    except KeyError, IndexError, TypeError:
        raise AssertionError(
            f"{call_id}: the recording has nothing at {edit.where}"
        ) from None
    if isinstance(held, str) and isinstance(edit.old, str):
        if held.count(edit.old) != 1:
            raise AssertionError(
                f"{call_id}: the recorded text at {edit.where} does not hold "
                f"{edit.old!r} exactly once"
            )
        holder[last] = held.replace(edit.old, edit.new)
    elif held != edit.old or type(held) is not type(edit.old):
        raise AssertionError(
            f"{call_id}: the recording holds {held!r} at {edit.where}, not {edit.old!r}"
        )
    else:
        holder[last] = copy.deepcopy(edit.new)
