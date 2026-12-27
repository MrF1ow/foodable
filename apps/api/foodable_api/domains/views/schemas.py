"""The shapes of the composite views: the viewer, and the page's resources in the
wire shapes of the routes that serve them one by one. ``page`` is null for a person
with no household: the web shows the create-household or no-household gate from the
viewer alone."""

from typing import Any

from pydantic import BaseModel, Field

from foodable_api.core.auth.routes import Me
from foodable_api.domains.agent.schemas import AgentActionList
from foodable_api.domains.foods.schemas import (
    FoodCatalog,
    PossibleDuplicates,
    ProductPageOut,
    ScoreSettingsOut,
)
from foodable_api.domains.goals.schemas import GoalDay, Goals, GoalsView
from foodable_api.domains.household.schemas import (
    AgentPermissions,
    AiConnectionList,
    HouseholdSettings,
    InviteList,
    MemberDirectory,
)
from foodable_api.domains.kitchen.schemas import FridgeRows, GroceryRows
from foodable_api.domains.notices.schemas import DismissalKeys
from foodable_api.domains.nutrition.schemas import MealItemOut
from foodable_api.domains.profile.schemas import ProfileOut
from foodable_api.domains.recipes.schemas import (
    RecipeEatenRows,
    RecipeRows,
    ShareLinkList,
)
from foodable_api.domains.rules.schemas import AllergenOut, HouseholdRules
from foodable_api.domains.water.schemas import WaterEntry
from foodable_api.domains.weight.schemas import WeightEntry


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
    """``share_link_count``: the live share links, null while ``mcp-share-links`` is
    off (the page has no Shared links row)."""

    profile: ProfileOut
    settings: HouseholdSettings
    members: MemberDirectory
    store_count: int
    place_count: int
    share_link_count: int | None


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


# ---- the Kitchen: each page's rows, whole, for the web to lay out


class KitchenFridgePage(BaseModel):
    profile: ProfileOut
    fridge: FridgeRows
    foods: FoodCatalog
    grocery: GroceryRows
    score: ScoreSettingsOut
    # Every recipe and ingredient, for "use soon" (what the expiring items go in).
    recipes: RecipeRows
    # ``strict-macros`` is on: the form adds a food with its four macros as required
    # fields (every food short of them asks again when it is picked, ``needs_macros``).
    macros_required: bool = False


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
    # ``strict-macros`` is on: the form adds a food with its four macros as required
    # fields (every food short of them asks again when it is picked, ``needs_macros``).
    macros_required: bool = False


class KitchenGroceriesView(BaseModel):
    viewer: Me
    page: KitchenGroceriesPage | None


class KitchenUsualsPage(BaseModel):
    profile: ProfileOut
    foods: FoodCatalog
    grocery: GroceryRows
    settings: HouseholdSettings
    # ``strict-macros`` is on: the form adds a food with its four macros as required
    # fields (every food short of them asks again when it is picked, ``needs_macros``).
    macros_required: bool = False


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
    """The catalog, and the recipes (``recipes`` without their ingredients)."""

    profile: ProfileOut
    foods: FoodCatalog
    recipes: RecipeRows


class SettingsSavedView(BaseModel):
    """Saved foods & recipes."""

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


# ---- the recipe pages: the rows each one lays out


class RecipeListPage(BaseModel):
    """Recipes: every recipe and ingredient, the catalog and the fridge."""

    profile: ProfileOut
    timezone: str
    recipes: RecipeRows
    foods: FoodCatalog
    fridge: FridgeRows


class RecipeListView(BaseModel):
    viewer: Me
    page: RecipeListPage | None


class RecipePagePage(BaseModel):
    """One recipe's page (and its compare page and cook sheet): the recipe's rows
    (none when it is not the household's), the members, the catalog, the fridge, the
    list, and who has the recipe in a meal today."""

    profile: ProfileOut
    timezone: str
    recipes: RecipeRows
    members: MemberDirectory
    foods: FoodCatalog
    fridge: FridgeRows
    grocery: GroceryRows
    eaten: RecipeEatenRows
    # ``strict-macros`` is on: the form adds a food with its four macros as required
    # fields (every food short of them asks again when it is picked, ``needs_macros``).
    macros_required: bool = False


class RecipePageView(BaseModel):
    viewer: Me
    page: RecipePagePage | None


class SettingsSharedLinksPage(BaseModel):
    """Settings > Household > Shared links: ``links`` is null while
    ``mcp-share-links`` is off (the page is a 404)."""

    profile: ProfileOut
    links: ShareLinkList | None
    recipes: RecipeRows
    members: MemberDirectory
    timezone: str


class SettingsSharedLinksView(BaseModel):
    viewer: Me
    page: SettingsSharedLinksPage | None


# ---- the shell every signed-in page draws

type NoticeParam = str | int | float | list[str] | None


class NoticeSubject(BaseModel):
    kind: str
    id: str
    recipeId: str | None = None  # noqa: N815 - TS's ``NoticeSubject`` key


class NoticeRelated(BaseModel):
    kind: str
    id: str
    name: str


class PageNotice(BaseModel):
    """One notice as a page renders it (TS's ``Notice``)."""

    code: str
    severity: str
    subject: NoticeSubject
    related: list[NoticeRelated]
    params: dict[str, NoticeParam]


class ShellPage(BaseModel):
    """What the shell around every page shows: the household's name and size, the
    members' picture versions, the bell's dot, and the household's open notices
    (also the possible-duplicate badge), counted on the household's day."""

    household_name: str
    member_count: int
    avatar_versions: dict[str, str]
    notifications_unread: bool
    notices: list[PageNotice]
    possible_duplicate_pairs: int
    today: str
    timezone: str


class ShellView(BaseModel):
    viewer: Me
    page: ShellPage | None


class MealItemRow(MealItemOut):
    """A meal item as stored (``meal_items``), every column."""

    meal_id: str
    user_id: str
    household_id: str | None
    created_at: str


class MealRow(BaseModel):
    """A meal as stored, with its items when the view reads them."""

    id: str
    user_id: str
    logged_at: str
    meal_type: str | None
    description: str
    calories: int | None
    protein_g: float | None
    carbs_g: float | None
    fat_g: float | None
    fiber_g: float | None
    sugar_g: float | None
    alcohol_g: float | None
    caffeine_mg: float | None
    servings: float | None
    notes: str | None
    idempotency_key: str | None
    log_batch_id: str | None = None
    later_in_batch: int = 0
    items: list[MealItemRow] = Field(default_factory=list[MealItemRow])
    # ``strict-macros`` is on and the meal has no items: its totals and items cannot
    # change, and it cannot be logged again (``is_locked_meal``). False while it is off.
    locked: bool = False
    # The log search's rows only: the food of a quick log (one item, its totals typed, on
    # a food that is still marked ``quick_logged``), else null. Only for matching a
    # row to its food: it is not ``food_id``, which would make the row a food to pick.
    quick_food_id: str | None = None


class TodayPage(BaseModel):
    """Today for one member and day (``loadToday``): the selected day's meals with
    their items, the Sunday week's meals
    (without items), water and goals, and the local dates with a log in the last
    400 days. ``date`` is the day asked for, or the member's today when that is
    not a real date. ``subject_name`` is set when the viewer reads a peer's day."""

    viewer_profile: ProfileOut
    subject_profile: ProfileOut
    subject_id: str
    subject_name: str | None
    date: str
    today: str
    household_today: str
    meals: list[MealRow]
    week_meals: list[MealRow]
    week_water: list[WaterEntry]
    goals: Goals | None
    goal_days: list[GoalDay]
    logged_dates: list[str]
    latest_weight: WeightEntry | None
    # ``strict-macros`` is on: the form adds a food with its four macros as required
    # fields (every food short of them asks again when it is picked, ``needs_macros``).
    macros_required: bool = False


class TodayView(BaseModel):
    viewer: Me
    page: TodayPage | None


class SettingsScorePage(BaseModel):
    """Settings > Product score (and its household editor): the viewer's settings,
    the household's default, and the viewer's own allergens."""

    profile: ProfileOut
    score: ScoreSettingsOut
    allergens: list[AllergenOut]


class SettingsScoreView(BaseModel):
    viewer: Me
    page: SettingsScorePage | None


class TrendsPage(BaseModel):
    """Trends for one member: their last 365 local days (``start`` to ``today``)
    of meals (without items), water, weigh-ins, standing goals and day overrides.
    ``subject_name`` is set when the viewer reads a peer's trends."""

    viewer_profile: ProfileOut
    subject_profile: ProfileOut
    subject_id: str
    subject_name: str | None
    today: str
    start: str
    timezone: str
    meals: list[MealRow]
    water: list[WaterEntry]
    weights: list[WeightEntry]
    goals: Goals | None
    goal_days: list[GoalDay]


class TrendsView(BaseModel):
    viewer: Me
    page: TrendsPage | None


class NotificationRowOut(BaseModel):
    """A stored notification as the inbox reads it (``notifications``)."""

    id: str
    household_id: str
    recipient_user_id: str
    kind: str
    bucket: str
    source: str
    notice_key: str
    subject_kind: str | None
    subject_id: str | None
    actor_user_id: str | None
    payload: dict[str, Any]
    created_at: str
    read_at: str | None
    snoozed_until: str | None
    snoozed_by: str | None
    dismissed_at: str | None
    dismissed_by: str | None
    resolved_at: str | None


class NotificationPrefOut(BaseModel):
    user_id: str
    kind: str
    enabled: bool


class HouseholdDismissalOut(BaseModel):
    id: str
    household_id: str
    code: str
    subject_kind: str
    subject_id: str
    related_key: str
    dismissed_by: str | None
    created_at: str


class NotificationsPage(BaseModel):
    """The Notifications inbox's rows for the viewer, read after the household's
    stored notifications were brought up to date: their rows, their choices, the
    household's dismissals, the members' names and the household's zone."""

    profile: ProfileOut
    timezone: str
    rows: list[NotificationRowOut]
    prefs: list[NotificationPrefOut]
    dismissals: list[HouseholdDismissalOut]
    member_names: dict[str, str]
    # Asked for with ``shell=true``: the shell, read before the rows so its sync
    # brings them up to date (the inbox page's one call).
    shell: ShellPage | None = None


class NotificationsView(BaseModel):
    viewer: Me
    page: NotificationsPage | None


# ---- the log sheet's search


class LogSearchPage(BaseModel):
    """The rows the log sheet's search merges (``buildLogSearchSources``): the
    person's history (meals matching the words, newest first; with no words, every
    meal of the recent window, for the web to keep the distinct ones), the catalog,
    the recipes, the fridge and the viewer's score settings. ``rate_limit`` and
    ``rate_remaining`` are the person's web-search bucket after this search."""

    rate_limit: int
    rate_remaining: int
    timezone: str
    recent: bool
    history: list[MealRow]
    foods: FoodCatalog
    recipes: RecipeRows
    fridge: FridgeRows
    score: ScoreSettingsOut
    # ``strict-macros`` is on: the form adds a food with its four macros as required
    # fields (every food short of them asks again when it is picked, ``needs_macros``).
    macros_required: bool = False


class LogSearchView(BaseModel):
    viewer: Me
    page: LogSearchPage | None


class LogSearchOff(BaseModel):
    """Products from the local copy for the words (none while it is not ready)
    and, for those that carry a barcode the household filed, the household food
    each barcode names."""

    hits: list[dict[str, Any]]
    barcode_food_ids: dict[str, str]
