"""The shapes of the composite views (I8): the viewer, and the page's resources in the
wire shapes of the routes that serve them one by one. ``page`` is null for a person
with no household: the web shows the create-household or no-household gate from the
viewer alone (Q68)."""

from pydantic import BaseModel

from foodable_api.core.auth.routes import Me
from foodable_api.domains.agent.schemas import AgentActionList
from foodable_api.domains.foods.schemas import (
    FoodCatalog,
    PossibleDuplicates,
    ProductPageOut,
    ScoreSettingsOut,
)
from foodable_api.domains.goals.schemas import GoalDay, GoalsView
from foodable_api.domains.household.schemas import (
    AgentPermissions,
    AiConnectionList,
    HouseholdSettings,
    InviteList,
    MemberDirectory,
)
from foodable_api.domains.kitchen.schemas import FridgeRows, GroceryRows
from foodable_api.domains.notices.schemas import DismissalKeys
from foodable_api.domains.profile.schemas import ProfileOut
from foodable_api.domains.rules.schemas import HouseholdRules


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


# ---- the Kitchen (P16): each page's rows, whole, for the web to lay out


class KitchenFridgePage(BaseModel):
    profile: ProfileOut
    fridge: FridgeRows
    foods: FoodCatalog
    grocery: GroceryRows
    score: ScoreSettingsOut


class KitchenFridgeView(BaseModel):
    viewer: Me
    page: KitchenFridgePage | None


class KitchenGroceriesPage(BaseModel):
    profile: ProfileOut
    grocery: GroceryRows
    fridge: FridgeRows
    # ``extra`` holds the archived foods a line or an item still names.
    foods: FoodCatalog
    rules: HouseholdRules
    score: ScoreSettingsOut
    dismissals: DismissalKeys


class KitchenGroceriesView(BaseModel):
    viewer: Me
    page: KitchenGroceriesPage | None


class KitchenUsualsPage(BaseModel):
    profile: ProfileOut
    foods: FoodCatalog
    grocery: GroceryRows
    settings: HouseholdSettings


class KitchenUsualsView(BaseModel):
    viewer: Me
    page: KitchenUsualsPage | None


class SettingsStoresPage(BaseModel):
    profile: ProfileOut
    grocery: GroceryRows
    rules: HouseholdRules


class SettingsStoresView(BaseModel):
    """Settings > Household > Stores and one store's page."""

    viewer: Me
    page: SettingsStoresPage | None


class SettingsPlacesPage(BaseModel):
    profile: ProfileOut
    fridge: FridgeRows


class SettingsPlacesView(BaseModel):
    viewer: Me
    page: SettingsPlacesPage | None


class SettingsSavedPage(BaseModel):
    profile: ProfileOut
    foods: FoodCatalog


class SettingsSavedView(BaseModel):
    """Saved foods & recipes: the foods half (the recipes come with their area)."""

    viewer: Me
    page: SettingsSavedPage | None


class KitchenProductPage(BaseModel):
    """A food's product page: ``product`` is null when the food is unknown or
    archived (the page is a 404). The fridge gives its stock, the list whether it is
    on it."""

    profile: ProfileOut
    product: ProductPageOut | None
    fridge: FridgeRows
    grocery: GroceryRows


class KitchenProductView(BaseModel):
    viewer: Me
    page: KitchenProductPage | None


class SettingsDuplicatesPage(BaseModel):
    profile: ProfileOut
    duplicates: PossibleDuplicates


class SettingsDuplicatesView(BaseModel):
    """Saved foods & recipes > Possible duplicates, and one pair's compare page."""

    viewer: Me
    page: SettingsDuplicatesPage | None
