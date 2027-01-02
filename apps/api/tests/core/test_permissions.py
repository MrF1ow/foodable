"""core/permissions.py: ``can()`` and ``TOOL_ACTIONS``, ported 1:1 from
``apps/server/src/domain/permissions.test.ts``.

The one addition is ``flags.manage`` (the owner switches flags in Settings >
Flags), an owner-only action the TypeScript app never had.
"""

import pytest

from foodable_api.core.permissions import (
    ALL_ACTIONS,
    PERMISSION_ROLES,
    ROLE_ACTIONS,
    TOOL_ACTIONS,
    Allowed,
    Denied,
    Target,
    can,
)

ME = "user-me"
OTHER = "user-other"

EVERYONE = ("member", "admin", "owner")
MANAGERS = ("admin", "owner")
OWNER = ("owner",)

# Who may take each action with no target. Every action must be a key.
GRANTS: dict[str, tuple[str, ...]] = {
    "household.manage": MANAGERS,
    "household.owner_only": OWNER,
    "household.restock": MANAGERS,
    "household.recipe_link_readers": OWNER,
    "household.align_recipe_versions": MANAGERS,
    "household.rotate_token": OWNER,
    "stores.manage": MANAGERS,
    "member.manage": OWNER,
    "member.transfer_ownership": OWNER,
    "member.change_role": OWNER,
    "member.remove": OWNER,
    "agents.household_switch": OWNER,
    "agents.undo_any": OWNER,
    "flags.view_owner_only": OWNER,
    "flags.manage": OWNER,
    "rules.edit_person": EVERYONE,
    "notification.act": EVERYONE,
    "notification.dismiss_everyone": MANAGERS,
    "notification.snooze_everyone": MANAGERS,
    "nutrition.edit": EVERYONE,
    "fridge.edit": EVERYONE,
    "grocery.edit": EVERYONE,
    "recipe.edit": EVERYONE,
    "recipe.delete_any": OWNER,
    "recipe.edit_person": EVERYONE,
    "food.edit": EVERYONE,
}


@pytest.mark.parametrize(
    ("action", "role"),
    [(action, role) for action in GRANTS for role in PERMISSION_ROLES],
)
def test_can_action_by_role(action: str, role: str) -> None:
    assert can(ME, role, action).ok is (role in GRANTS[action])


def test_the_table_covers_every_action_and_role_actions_agrees_with_it() -> None:
    assert set(ALL_ACTIONS) == set(GRANTS)
    for role in PERMISSION_ROLES:
        granted = {action for action, roles in GRANTS.items() if role in roles}
        assert set(ROLE_ACTIONS[role]) == granted


def test_a_refusal_names_who_can_do_it() -> None:
    assert can(ME, "member", "household.rotate_token") == Denied(
        "Only the household owner can do that."
    )
    assert can(ME, "member", "household.manage") == Denied(
        "Only the household owner or an admin can do that."
    )


def test_the_owner_cannot_transfer_change_the_role_of_or_remove_themselves() -> None:
    me = Target(user_id=ME)
    assert can(ME, "owner", "member.transfer_ownership", me) == Denied(
        "You are already the owner."
    )
    assert can(ME, "owner", "member.change_role", me) == Denied(
        "You are the owner. Transfer ownership to change your role."
    )
    assert can(ME, "owner", "member.remove", me) == Denied(
        "You can't remove yourself. Make someone else the owner first."
    )


def test_the_owner_may_aim_the_member_actions_at_someone_else() -> None:
    for action in ("member.transfer_ownership", "member.change_role", "member.remove"):
        for role in ("member", "admin"):
            assert can(ME, "owner", action, Target(user_id=OTHER, role=role)).ok


def test_an_admin_cannot_remove_re_role_or_hand_over_to_anyone() -> None:
    for action in ("member.transfer_ownership", "member.change_role", "member.remove"):
        for role in ("owner", "admin", "member"):
            assert not can(ME, "admin", action, Target(user_id=OTHER, role=role)).ok


def test_anyone_edits_their_own_rules_someone_elses_needs_a_manager() -> None:
    for role in PERMISSION_ROLES:
        assert can(ME, role, "rules.edit_person", Target(user_id=ME)).ok
        assert can(ME, role, "rules.edit_person").ok
    elsewhere = Target(user_id=OTHER)
    assert can(ME, "member", "rules.edit_person", elsewhere) == Denied(
        "You can only edit your own rules."
    )
    assert can(ME, "admin", "rules.edit_person", elsewhere).ok
    assert can(ME, "owner", "rules.edit_person", elsewhere).ok


def test_anyone_edits_their_own_recipe_version_someone_elses_needs_the_owner() -> None:
    for role in PERMISSION_ROLES:
        assert can(ME, role, "recipe.edit_person", Target(user_id=ME)).ok
        assert can(ME, role, "recipe.edit_person").ok
    elsewhere = Target(user_id=OTHER)
    for role in ("member", "admin"):
        assert can(ME, role, "recipe.edit_person", elsewhere) == Denied(
            "Only the household owner can change someone else's version of a "
            "recipe or their portions."
        )
    assert can(ME, "owner", "recipe.edit_person", elsewhere).ok


def test_only_a_notifications_own_person_acts_on_it_whatever_their_role() -> None:
    for role in PERMISSION_ROLES:
        assert can(ME, role, "notification.act", Target(user_id=ME)).ok
        assert can(ME, role, "notification.act", Target(user_id=OTHER)) == Denied(
            "That notification belongs to someone else."
        )


def test_an_unknown_role_or_action_is_refused_not_raised() -> None:
    assert not can(ME, "guest", "fridge.edit").ok
    for role in ("constructor", "toString", "__proto__", "__class__", ""):
        assert not can(ME, role, "household.manage").ok
    assert not can(ME, "owner", "no.such_action").ok


def test_a_target_changes_nothing_for_an_action_with_no_target_rule() -> None:
    for role in PERMISSION_ROLES:
        assert can(ME, role, "household.manage", Target(user_id=OTHER)).ok is (
            role in GRANTS["household.manage"]
        )


def test_allowed_is_one_value_and_carries_no_reason() -> None:
    assert can(ME, "owner", "fridge.edit") == Allowed()


# --- TOOL_ACTIONS

# The guarded tools of apps/server/src/domain/permissions.ts, less the two plan
# tools (unplan_recipe, update_plan) the pre-logging change removed.
TS_TOOL_ACTIONS = {
    "clear_checked_grocery_lines": "grocery.edit",
    "clear_grocery_list": "grocery.edit",
    "clear_recipe_variant": "recipe.edit",
    "delete_fridge_item": "fridge.edit",
    "delete_fridge_items": "fridge.edit",
    "delete_fridge_location": "fridge.edit",
    "delete_grocery_line": "grocery.edit",
    "delete_grocery_lines": "grocery.edit",
    "delete_meal": "nutrition.edit",
    "delete_recipe": "recipe.edit",
    "delete_store": "stores.manage",
    "delete_water": "nutrition.edit",
    "delete_weight": "nutrition.edit",
    "discard_fridge_item": "fridge.edit",
    "discard_recipe_draft": "recipe.edit",
    "dismiss_notice": "notification.dismiss_everyone",
    "merge_foods": "food.edit",
    "move_fridge_items": "fridge.edit",
    "move_grocery_lines": "grocery.edit",
    "remove_recipe_ingredient": "recipe.edit",
    "remove_usual": "grocery.edit",
    "reorder_stores": "stores.manage",
    "set_nutrition_goals": "nutrition.edit",
    "set_store_sections": "stores.manage",
    "snooze_notice": "notification.snooze_everyone",
    "update_grocery_line": "grocery.edit",
    "update_store": "stores.manage",
    "upsert_food": "food.edit",
}


def test_tool_actions_are_todays_28_guarded_tools() -> None:
    assert dict(TOOL_ACTIONS) == TS_TOOL_ACTIONS
    assert len(TOOL_ACTIONS) == 28


def test_every_tool_action_is_one_the_owner_holds() -> None:
    owner = set(ROLE_ACTIONS["owner"])
    for action in TOOL_ACTIONS.values():
        assert action in owner


def test_store_tools_need_a_manager_the_rest_are_everyday() -> None:
    for tool in (
        "update_store",
        "delete_store",
        "reorder_stores",
        "set_store_sections",
    ):
        assert TOOL_ACTIONS[tool] == "stores.manage"
        assert not can(ME, "member", TOOL_ACTIONS[tool]).ok
        assert can(ME, "admin", TOOL_ACTIONS[tool]).ok
    managers_only = {
        "stores.manage",
        "notification.dismiss_everyone",
        "notification.snooze_everyone",
    }
    for tool, action in TOOL_ACTIONS.items():
        if action not in managers_only:
            assert (tool, can(ME, "member", action).ok) == (tool, True)


def test_dismiss_and_snooze_for_everyone_are_a_managers_never_a_members() -> None:
    for tool in ("dismiss_notice", "snooze_notice"):
        action = TOOL_ACTIONS[tool]
        assert not can(ME, "member", action).ok
        assert can(ME, "admin", action).ok
        assert can(ME, "owner", action).ok
