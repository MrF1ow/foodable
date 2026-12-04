"""The shapes of the composite views (I8): the viewer, and the page's resources in the
wire shapes of the routes that serve them one by one. ``page`` is null for a person
with no household: the web shows the create-household or no-household gate from the
viewer alone (Q68)."""

from pydantic import BaseModel

from foodable_api.core.auth.routes import Me
from foodable_api.domains.agent.schemas import AgentActionList
from foodable_api.domains.goals.schemas import GoalDay, GoalsView
from foodable_api.domains.household.schemas import (
    AgentPermissions,
    AiConnectionList,
    HouseholdSettings,
    InviteList,
    MemberDirectory,
)
from foodable_api.domains.profile.schemas import ProfileOut


class SettingsPage(BaseModel):
    profile: ProfileOut


class SettingsView(BaseModel):
    """Settings home, Account, Time zone, Units, Nutrients, Help, Flags and the
    household pages' shell."""

    viewer: Me
    page: SettingsPage | None


class SettingsGoalsPage(BaseModel):
    profile: ProfileOut
    goals: GoalsView
    days: list[GoalDay]


class SettingsGoalsView(BaseModel):
    viewer: Me
    page: SettingsGoalsPage | None


class SettingsAiConnectionsPage(BaseModel):
    profile: ProfileOut
    connections: AiConnectionList
    permissions: AgentPermissions
    actions: AgentActionList
    members: MemberDirectory


class SettingsAiConnectionsView(BaseModel):
    viewer: Me
    page: SettingsAiConnectionsPage | None


class SettingsHouseholdPage(BaseModel):
    profile: ProfileOut
    settings: HouseholdSettings
    members: MemberDirectory
    store_count: int
    place_count: int


class SettingsHouseholdView(BaseModel):
    viewer: Me
    page: SettingsHouseholdPage | None


class SettingsHouseholdInvitesPage(BaseModel):
    profile: ProfileOut
    settings: HouseholdSettings
    # Null when the viewer may not manage members: the page is then the Not allowed
    # gate, as ``GET /api/v1/household/invites`` would answer 403.
    invites: InviteList | None


class SettingsHouseholdInvitesView(BaseModel):
    viewer: Me
    page: SettingsHouseholdInvitesPage | None
