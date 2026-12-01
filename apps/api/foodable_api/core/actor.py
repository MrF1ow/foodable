"""Who a database transaction runs as (I5).

A person acts as a ``UserActor``, the household's bot token as a ``HouseholdActor``,
and background work as the ``SystemActor``. ``run(actor)`` in ``core/db.py`` picks the
pool and the four transaction settings from this, so row level security sees the same
facts it sees when the Bun app runs.
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class UserActor:
    user_id: str
    household_id: str | None


@dataclass(frozen=True, slots=True)
class HouseholdActor:
    household_id: str


@dataclass(frozen=True, slots=True)
class SystemActor:
    pass


Actor = UserActor | HouseholdActor | SystemActor


def jwt_sub_and_household(actor: Actor) -> tuple[str, str]:
    """The ``request.jwt.claim.sub`` and ``app.household_id`` the actor's run sets."""
    match actor:
        case UserActor(user_id=user_id, household_id=household_id):
            return user_id, household_id or ""
        case HouseholdActor(household_id=household_id):
            return "", household_id
        case SystemActor():
            return "", ""
