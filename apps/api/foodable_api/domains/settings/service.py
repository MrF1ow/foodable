"""Which kinds of notification a person gets, and turning one on or off
(``settingsFor`` in ``mcp/tools/notices.ts``, ``setPref`` in
``domain/notifications.ts``).

Only the person themselves sets their own, and Allergens is always on. A choice
equal to the kind's default stores no row, and removes an old one.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import cast

from foodable_api.core import clock
from foodable_api.core.actor import Actor
from foodable_api.core.db import Tx, run
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.notify import NOTIFICATION_KINDS, Pref, kind_enabled
from foodable_api.core.permissions import Denied, Target, can
from foodable_api.domains.profile.service import js_iso
from foodable_api.domains.settings import repository
from foodable_api.domains.settings.schemas import Kind, NotificationSetting

# What each kind is called where a person sees it (``copy/notifications.ts``).
LABELS: Mapping[str, str] = MappingProxyType(
    {
        "allergens": "Allergens",
        "food_expiring": "Food expiring",
        "running_low": "Running low",
        "weigh_in_due": "Weigh-in due",
        "recipe_changes": "Recipe changes by others",
        "week_plan_changes": "Week plan changes",
        "new_usuals": "New usual products",
    }
)

ALLERGENS_LOCKED = "Allergen notifications can't be turned off."

# Kinds nothing sends any more: a person is not offered them, and a choice for one
# (an agent echoing back what it read before) is ignored until the registry drops it.
RETIRED_KINDS: frozenset[str] = frozenset({"week_plan_changes"})


def _setting(kind: Kind, prefs: list[Pref]) -> NotificationSetting:
    spec = NOTIFICATION_KINDS[kind]
    return NotificationSetting.model_validate(
        {
            "kind": kind,
            "label": LABELS[kind],
            "enabled": False if kind in RETIRED_KINDS else kind_enabled(prefs, kind),
            "can_turn_off": spec.can_disable,
        }
    )


async def prefs_of(tx: Tx, household_id: str, user_id: str) -> list[Pref]:
    """The person's stored choices (``listPrefs``), inside the caller's run."""
    rows = await repository.list_prefs(tx, household_id, user_id)
    return [Pref(str(r["user_id"]), str(r["kind"]), bool(r["enabled"])) for r in rows]


async def settings_for(
    actor: Actor, household_id: str, user_id: str
) -> list[NotificationSetting]:
    """Every kind still sent, in the registry's order, as this person gets it."""
    async with run(actor) as tx:
        rows = await repository.list_prefs(tx, household_id, user_id)
    prefs = [Pref(str(r["user_id"]), str(r["kind"]), bool(r["enabled"])) for r in rows]
    return [
        _setting(cast(Kind, kind), prefs)
        for kind in NOTIFICATION_KINDS
        if kind not in RETIRED_KINDS
    ]


async def set_setting(
    actor: Actor,
    household_id: str,
    person: tuple[str, str],
    kind: Kind,
    enabled: bool,
) -> NotificationSetting:
    """Turn ``kind`` on or off for ``person`` (their id and role), who sets it."""
    user_id, role = person
    if kind in RETIRED_KINDS:
        return _setting(kind, [])
    spec = NOTIFICATION_KINDS[kind]
    if not spec.can_disable and not enabled:
        raise ApiError(Code.invalid_input, ALLERGENS_LOCKED)
    verdict = can(user_id, role, "notification.act", Target(user_id=user_id))
    if isinstance(verdict, Denied):
        raise ApiError(Code.forbidden, verdict.reason)
    async with run(actor) as tx:
        if enabled == spec.default_on:
            await repository.delete_pref(tx, household_id, user_id, kind)
        else:
            await repository.upsert_pref(
                tx, household_id, user_id, kind, enabled, js_iso(clock.now())
            )
    settings = await settings_for(actor, household_id, user_id)
    return next(s for s in settings if s.kind == kind)


def settings_text(settings: list[NotificationSetting]) -> str:
    return "\n".join(
        f"{s.label} [kind: {s.kind}]: {'on' if s.enabled else 'off'}"
        f"{'' if s.can_turn_off else ' (always on)'}"
        for s in settings
    )


def setting_text(setting: NotificationSetting) -> str:
    return f"{setting.label} is {'on' if setting.enabled else 'off'}."
