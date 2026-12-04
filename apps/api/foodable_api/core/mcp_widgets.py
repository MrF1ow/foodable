"""The chat widgets as ``ui://`` resources: TS's ``registerWidgetResource`` calls
(``apps/server/src/mcp/tools/*.ts``), each read from the file ``bun run widgets:build``
writes to ``packages/widgets/dist/``."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class WidgetResource:
    """One widget's ``resources/list`` entry, and the built file it reads."""

    file: str
    name: str
    title: str
    description: str

    @property
    def uri(self) -> str:
        return f"ui://widget/v2/{self.file}"


WIDGET_RESOURCES: tuple[WidgetResource, ...] = (
    WidgetResource(
        file="import-meals.html",
        name="import-meals-widget",
        title="Import Meals",
        description="Interactive importer for a meal-history export: reads the file in the browser, maps its columns, previews the rows, then writes them via bulk_import_meals.",
    ),
    WidgetResource(
        file="product-score.html",
        name="product-score",
        title="Product score",
        description="A product's score, what it rests on and each member's check, for rate_product.",
    ),
    WidgetResource(
        file="nutrition-summary.html",
        name="nutrition-summary-widget",
        title="Nutrition Summary Dashboard",
        description="Interactive dashboard UI for get_nutrition_summary: macro tiles vs goals and a per-day breakdown, with automatic light/dark theming.",
    ),
    WidgetResource(
        file="goal-progress.html",
        name="goal-progress-widget",
        title="Goal Progress",
        description="Interactive UI for get_goal_progress: intake-vs-goal rings for a single day plus body-weight progress, with automatic light/dark theming.",
    ),
    WidgetResource(
        file="meal-logged.html",
        name="meal-logged-widget",
        title="Meal Logged",
        description="Interactive UI shown after log_meal: the day's running intake-vs-goal rings, with automatic light/dark theming. Shows nothing when no nutrition goals are set.",
    ),
    WidgetResource(
        file="trends.html",
        name="trends-widget",
        title="Trends",
        description="Interactive UI for get_trends: a 7/14/30-day toggle over a daily calories chart and trailing-average-vs-goal rings, with automatic light/dark theming.",
    ),
    WidgetResource(
        file="weight-trends.html",
        name="weight-trends-widget",
        title="Weight Trends",
        description="Interactive UI for get_weight_trends: a 7/14/30-day toggle over a weight-over-time chart (data-scaled axis, target line) plus latest/change/target stats, with automatic light/dark theming.",
    ),
    WidgetResource(
        file="fridge.html",
        name="fridge-widget",
        title="Fridge",
        description="Interactive UI for get_fridge: locations with their items, with automatic light/dark theming.",
    ),
    WidgetResource(
        file="use-soon.html",
        name="use-soon",
        title="Use soon",
        description="Items about to expire and the recipe that uses them, for list_expiring.",
    ),
    WidgetResource(
        file="grocery-list.html",
        name="grocery-list-widget",
        title="Grocery List",
        description="Interactive UI for list_grocery_lines: stores, sections, and lines with already-have tags and check-off.",
    ),
    WidgetResource(
        file="restock-nudge.html",
        name="restock-nudge",
        title="Restock",
        description="The usuals that are due or running low, with Add to list, for list_usuals.",
    ),
    WidgetResource(
        file="recipe-card.html",
        name="recipe-card",
        title="Recipe",
        description="A recipe with what the fridge covers and Cook behind a confirm step, for get_recipe.",
    ),
    WidgetResource(
        file="week-plan.html",
        name="week-plan",
        title="Week plan",
        description="The week's planned recipes by day, with Remove and add-missing-to-groceries, for get_week_plan.",
    ),
    WidgetResource(
        file="attention.html",
        name="attention",
        title="Notifications",
        description="The person's notification inbox as one card: unread count and what is waiting.",
    ),
)

__all__ = ["WIDGET_RESOURCES", "WidgetResource"]
