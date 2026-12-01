"""The one permission check: ``can(user_id, role, action, target)`` (I2, Q11).

A port of ``apps/server/src/domain/permissions.ts``: the same roles, the same actions
per role, the same target rules and the same refusal texts. "May this person do that"
questions in the api and its MCP tools go through ``can`` rather than reading a role by
hand. Pure: no database, no clock.

One action is new: ``flags.manage``, the owner switching flags in Settings > Flags
(I7). The TypeScript app had no such switch.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

type Role = Literal["member", "admin", "owner"]

PERMISSION_ROLES: tuple[Role, ...] = ("member", "admin", "owner")

EVERYDAY: tuple[str, ...] = (
    "nutrition.edit",
    "fridge.edit",
    "grocery.edit",
    "recipe.edit",
    "food.edit",
    "notification.act",
    "rules.edit_person",
    "recipe.edit_person",
)

MANAGER_ONLY: tuple[str, ...] = (
    "household.manage",
    "household.restock",
    "household.align_recipe_versions",
    "stores.manage",
    "notification.dismiss_everyone",
    "notification.snooze_everyone",
)

OWNER_ONLY: tuple[str, ...] = (
    "household.owner_only",
    "household.recipe_link_readers",
    "household.rotate_token",
    "member.manage",
    "member.transfer_ownership",
    "member.change_role",
    "member.remove",
    "agents.household_switch",
    "agents.undo_any",
    "flags.view_owner_only",
    "flags.manage",
    "recipe.delete_any",
)

ROLE_ACTIONS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "member": EVERYDAY,
        "admin": (*EVERYDAY, *MANAGER_ONLY),
        "owner": (*EVERYDAY, *MANAGER_ONLY, *OWNER_ONLY),
    }
)

ALL_ACTIONS: tuple[str, ...] = ROLE_ACTIONS["owner"]

_OWNER_ONLY = frozenset(OWNER_ONLY)


@dataclass(frozen=True, slots=True)
class Allowed:
    ok: Literal[True] = True


@dataclass(frozen=True, slots=True)
class Denied:
    reason: str
    ok: Literal[False] = False


type Permission = Allowed | Denied


@dataclass(frozen=True, slots=True)
class Target:
    """Who the action is aimed at, when it is aimed at a person."""

    user_id: str | None = None
    role: str | None = None


def _denied(action: str) -> Denied:
    if action in _OWNER_ONLY:
        return Denied("Only the household owner can do that.")
    return Denied("Only the household owner or an admin can do that.")


def actions_for(role: str | None) -> tuple[str, ...]:
    """What ``role`` is granted before target rules; nothing for an unknown role."""
    if role is None:
        return ()
    return ROLE_ACTIONS.get(role, ())


def can(
    user_id: str, role: str | None, action: str, target: Target | None = None
) -> Permission:
    """Whether the person ``user_id`` with ``role`` may take ``action`` at ``target``.

    Target rules, as today: the owner cannot aim the member actions at themselves;
    anyone edits their own rules, someone else's needs a manager; anyone edits their
    own recipe version and portions, someone else's needs the owner; only a
    notification's own person acts on it. An unknown role holds nothing.
    """
    held = actions_for(role)
    if action not in held:
        return _denied(action)
    other_id = target.user_id if target is not None else None
    aimed = other_id is not None
    self_aimed = aimed and other_id == user_id
    match action:
        case "member.transfer_ownership" if self_aimed:
            return Denied("You are already the owner.")
        case "member.change_role" if self_aimed:
            return Denied("You are the owner. Transfer ownership to change your role.")
        case "member.remove" if self_aimed:
            return Denied(
                "You can't remove yourself. Make someone else the owner first."
            )
        case "rules.edit_person" if (
            aimed and not self_aimed and "household.manage" not in held
        ):
            return Denied("You can only edit your own rules.")
        case "recipe.edit_person" if (
            aimed and not self_aimed and "household.owner_only" not in held
        ):
            return Denied(
                "Only the household owner can change someone else's version of a "
                "recipe or their portions."
            )
        case "notification.act" if aimed and not self_aimed:
            return Denied("That notification belongs to someone else.")
        case _:
            return Allowed()


# The action a guarded MCP tool takes, keyed by the name its handler passes to
# ``run_destructive`` (I10). Every guarded tool is here (29 tools, Q55).
TOOL_ACTIONS: Mapping[str, str] = MappingProxyType(
    {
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
        "unplan_recipe": "recipe.edit",
        "update_grocery_line": "grocery.edit",
        "update_plan": "recipe.edit",
        "update_store": "stores.manage",
    }
)
