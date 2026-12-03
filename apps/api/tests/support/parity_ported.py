"""The tools the api has ported, declared here and not read off the registry.

The parity replay (``tests/parity/test_parity.py``) runs the goldens of these tools
and skips the rest. Read off the registry, a tool that fell out of registration
would skip its goldens and leave the suite green; declared here, the replay fails
until the registry and this list agree. A phase that ports a tool adds it here, in
its domain's line.

``EXPECTED_FAIL`` names recorded calls of a ported tool that cannot answer as
recorded yet, each with why. They are strict expected failures: the replay runs
them in order, the test is an expected failure while the call differs from its
golden, and fails once it matches, so the entry is removed then (P13 clears
``delete_account#2``). Declared one by one, so any other drift in that tool's goldens
still fails.

``PARTLY_UNREPLAYED`` names recorded calls whose answer partly reads rows that
calls the replay skips wrote: only that part is masked, everything else is held to
the golden strictly.
"""

import copy
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

PORTED: frozenset[str] = frozenset(
    {
        # P7: profile
        "get_profile",
        "get_current_time",
        "set_timezone",
        "set_weight_unit",
        "set_widget_display",
        "set_alcohol_tracking",
        # P7: settings (the goldens file them under notices)
        "get_notification_settings",
        "set_notification_settings",
        # P7: water
        "log_water",
        "get_water",
        "delete_water",
        # P7: weight (get_weight_trends lands with insights, P10)
        "log_weight",
        "get_weight",
        "update_weight",
        "delete_weight",
        # P7: rules
        "get_household_rules",
        "set_household_rules",
        # P8: household (adding people, roles, ownership, removal and the bot
        # token have no tool: they are app routes)
        "list_members",
        "get_household_config",
        "update_household_config",
        "delete_account",
        # P9: foods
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
        # P10: nutrition (meals, import, reads; get_weight_trends needs goals and
        # insights, Q73)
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
        # P10: goals
        "set_nutrition_goals",
        "get_goal_progress",
    }
)

EXPECTED_FAIL: dict[str, str] = {
    # The recording removed the member's rows in every domain; until each domain
    # that holds them has its removal hook, the replay would answer differently.
    "delete_account#2": "checked from P13 when every hook exists (Q74)",
}


# ---- calls that read what unported calls wrote

# The day these read holds meals that unported tools wrote earlier in the
# recording (log_recipe_portion#1, P12; eat_fridge_item#1, P11): the replay skips
# those calls, so the day lacks them (724 kcal).
UNPORTED_MEAL_IDS = ("{{id:log_recipe_portion#", "{{id:eat_fridge_item#")
UNPORTED_MEAL_NAMES = frozenset({"1 portion Chicken fried rice", "100 g Pasta"})
UNREPLAYED = "(depends on calls the replay skips)"
_ENTRY_BREAK = "\n\n---\n\n"


def _content(outcome: Any) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """The result and its one content block, when the outcome has them."""
    if not isinstance(outcome, dict):
        return None
    result = cast(dict[str, Any], outcome).get("result")
    if not isinstance(result, dict):
        return None
    found = cast(dict[str, Any], result)
    content = found.get("content")
    if not isinstance(content, list) or len(cast(list[Any], content)) != 1:
        return None
    return found, cast(list[dict[str, Any]], content)[0]


def without_unported_meal_entries(outcome: Any) -> Any:
    """``get_meals``' list without the entries the skipped calls wrote."""
    masked = copy.deepcopy(outcome)
    found = _content(masked)
    if found is not None:
        _, block = found
        entries = str(block.get("text", "")).split(_ENTRY_BREAK)
        block["text"] = _ENTRY_BREAK.join(
            e for e in entries if not any(m in e for m in UNPORTED_MEAL_IDS)
        )
    return masked


def without_day_progress(outcome: Any) -> Any:
    """``log_meal``'s answer without what the day's other meals decide: the
    "Daily progress" block, the day's totals, and the skipped calls' meals in the
    day's list. The logged meal, its rows and every other line stay compared."""
    masked = copy.deepcopy(outcome)
    found = _content(masked)
    if found is None:
        return masked
    result, block = found
    text = str(block.get("text", ""))
    start = text.find("\n\nDaily progress (")
    if start >= 0:
        end = text.find("\n\n", start + 2)
        block["text"] = (
            text[:start]
            + f"\n\nDaily progress {UNREPLAYED}"
            + (text[end:] if end >= 0 else "")
        )
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        if "totals" in structured:
            structured["totals"] = UNREPLAYED
        meals = cast(dict[str, Any], structured).get("meals")
        if isinstance(meals, list):
            structured["meals"] = [
                m
                for m in cast(list[Any], meals)
                if not (
                    isinstance(m, dict)
                    and cast(dict[str, Any], m).get("description")
                    in UNPORTED_MEAL_NAMES
                )
            ]
    return masked


@dataclass(frozen=True, slots=True)
class Unreplayed:
    """A recorded call whose answer partly reads what calls the replay skips
    wrote. ``mask`` drops exactly that part, from the replay's outcome and the
    golden's alike: the rest is compared strictly, and the whole call is a strict
    expected failure until it answers as recorded (then the entry goes)."""

    reason: str
    mask: Callable[[Any], Any]


PARTLY_UNREPLAYED: dict[str, Unreplayed] = {
    "get_meals#6": Unreplayed(
        "checked from P12, once eat_fridge_item and log_recipe_portion run",
        without_unported_meal_entries,
    ),
    "log_meal#9": Unreplayed(
        "checked from P12, once eat_fridge_item and log_recipe_portion run",
        without_day_progress,
    ),
}
