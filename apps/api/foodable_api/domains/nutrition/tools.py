"""The nutrition tools: thin adapters over ``service`` (``mcp/tools/nutrition.ts``,
``nutrition-insights.ts``, and ``get_weight_trends`` from ``weight.ts``)."""

from typing import Any

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_request
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent

from foodable_api.core import clock
from foodable_api.core.guard import destructive_outcome
from foodable_api.core.mcp import text_resource
from foodable_api.core.origin import base_url
from foodable_api.core.tool_context import current_context
from foodable_api.domains.foods import service as foods
from foodable_api.domains.goals import service as goals
from foodable_api.domains.nutrition import service
from foodable_api.domains.nutrition.schemas import (
    BULK_IMPORT_MEALS_SPEC,
    DELETE_MEAL_SPEC,
    EXPORT_ALL_DATA_SPEC,
    GET_MEAL_PATTERNS_SPEC,
    GET_MEALS_SPEC,
    GET_NUTRITION_SUMMARY_SPEC,
    GET_TRENDS_SPEC,
    GET_WEIGHT_TRENDS_SPEC,
    LOG_MEAL_SPEC,
    SEARCH_MEALS_SPEC,
    START_MEAL_IMPORT_SPEC,
    UPDATE_MEAL_SPEC,
    BulkImportMealsArgs,
    DeleteMealArgs,
    ExportAllDataArgs,
    GetMealPatternsArgs,
    GetMealsArgs,
    GetNutritionSummaryArgs,
    GetTrendsArgs,
    GetWeightTrendsArgs,
    ImportRowArg,
    LogMealArgs,
    MealItemArg,
    SearchMealsArgs,
    StartMealImportArgs,
    UpdateMealArgs,
    widget_meta,
)
from foodable_api.domains.profile import service as profile


def _text(text: str, structured: Any = None) -> ToolResult:
    return ToolResult(
        content=[TextContent(type="text", text=text)], structured_content=structured
    )


def _specs(items: list[MealItemArg]) -> list[service.MealItemSpec]:
    return [
        service.MealItemSpec(
            food_id=i.food_id,
            recipe_id=i.recipe_id,
            name=i.name,
            amount=i.amount,
            unit=i.unit,
            portions=i.portions,
            new_food=i.new_food,
        )
        for i in items
    ]


def _given_totals(args: LogMealArgs | UpdateMealArgs) -> dict[str, Any]:
    return {k: getattr(args, k) for k in service.NUTRIENTS}


def _alcohol_note(meal: dict[str, Any], alcohol: str | None) -> str:
    return goals.alcohol_hidden_note(
        (meal.get("alcohol_g") or 0) > 0, alcohol, "Alcohol saved with this meal"
    )


async def log_meal(args: LogMealArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        user_id = await ctx.write_user_id(args.user_id, args.target_member)
        display = await service.display_for(ctx.actor)
        iso, note = await profile.resolve_write_timestamp(
            ctx.actor, user_id, args.logged_at, allow_future=True
        )
        write = service.MealWrite(
            description=args.description,
            meal_type=args.meal_type,
            **_given_totals(args),
            logged_at=iso,
            notes=args.notes,
            idempotency_key=args.idempotency_key,
        )
        try:
            logged = await service.log_meal(
                ctx.actor,
                user_id,
                write,
                _specs(args.items) if args.items else None,
                ctx.caller_household_id,
                args.on_similar or "ask",
                through=args.through,
                check_numbers=True,
                unsent=args.null_nutrients,
            )
        except foods.SimilarFoodsError as error:
            progress = await service.meal_progress(
                ctx.actor,
                user_id,
                None,
                "logged",
                display,
                logged_at_iso=iso or profile.js_iso(clock.now()),
                status="similar_foods",
                similar=foods.similar_foods_wire(error.entries),
            )
            return _text(
                foods.similar_foods_text(error.entries) + progress.section,
                progress.structured,
            )
        meal = logged.meal
        extra = "".join(logged.notes)
        header = (
            "Meal already logged (idempotent retry):"
            if logged.deduplicated
            else "Meal logged:"
        )
        progress = await service.meal_progress(
            ctx.actor, user_id, meal, "logged", display
        )
        text = (
            f"{header}\n{service.format_meal(meal, display.alcohol)}{progress.section}"
            f"{_alcohol_note(meal, display.alcohol)}"
            f"{service.missing_nutrient_note(meal, logged.strict)}{note}{extra}"
            f"{service.range_note(logged)}"
        )
        return _text(text, progress.structured)

    return await ctx.analytics("log_meal", handle)


async def update_meal(args: UpdateMealArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        user_id = await ctx.write_user_id(args.user_id, args.target_member)
        display = await service.display_for(ctx.actor)
        iso, note = await profile.resolve_write_timestamp(
            ctx.actor, user_id, args.logged_at, allow_future=True
        )
        given = {
            k: getattr(args, k)
            for k in (
                "description",
                "meal_type",
                *service.NUTRIENTS,
                "notes",
            )
            if getattr(args, k) is not None
        }
        if iso is not None:
            given["logged_at"] = iso
        logged = await service.edit_meal(
            ctx.actor,
            user_id,
            args.id,
            given,
            _specs(args.items) if args.items is not None else None,
            ctx.caller_household_id,
            check_numbers=True,
            unsent=args.null_nutrients,
        )
        meal = logged.meal
        extra = "".join(logged.notes)
        progress = await service.meal_progress(
            ctx.actor, user_id, meal, "updated", display
        )
        text = (
            f"Meal updated:\n{service.format_meal(meal, display.alcohol)}"
            f"{progress.section}{_alcohol_note(meal, display.alcohol)}"
            f"{service.missing_nutrient_note(meal, logged.strict)}{note}{extra}"
        )
        return _text(text, progress.structured)

    return await ctx.analytics("update_meal", handle)


async def delete_meal(args: DeleteMealArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        user_id = await ctx.write_user_id(args.user_id, args.target_member)
        return await service.delete_meal_as_agent(
            ctx.caller, user_id, args.id, args.scope or "one"
        )

    return await ctx.analytics("delete_meal", handle, outcome=destructive_outcome)


async def start_meal_import(args: StartMealImportArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        user_id = await ctx.write_user_id(args.user_id, None)
        display = await service.display_for(ctx.actor)
        tz = profile.timezone_of(await profile.get_profile(ctx.actor, user_id))
        structured = service.start_import_payload(
            tz or "UTC", tz is not None, display.widgets, display.alcohol, user_id
        )
        if display.widgets:
            text = (
                "Importer ready — pick your export file in the panel above. Nothing "
                "is saved until you confirm the preview."
            )
            if tz is None:
                text += (
                    " Note: this account has no timezone set, so times will be read "
                    "as UTC. Offer to set it first."
                )
        else:
            text = (
                "This account has widgets turned off, so the importer cannot be "
                "shown. Ask the user to paste their export (or enable widgets with "
                "set_widget_display), then import it yourself with bulk_import_meals."
            )
        return _text(text, structured)

    return await ctx.analytics("start_meal_import", handle)


_WROTE = frozenset({"created", "deduplicated", "would_create", "would_deduplicate"})


def _import_outcome(result: object) -> tuple[bool, str | None]:
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict) and structured.get("status") == "failed":  # pyright: ignore[reportUnknownMemberType]
        return False, "import_failed"
    return True, None


def _alcohol(row: ImportRowArg) -> float:
    return row.alcohol_g or 0


async def bulk_import_meals(args: BulkImportMealsArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        user_id = await ctx.write_user_id(args.user_id, args.target_member)
        display = await service.display_for(ctx.actor)
        rows = [
            service.ImportRow(**row.model_dump(exclude_unset=True, exclude_none=False))
            for row in args.meals
        ]
        done = await service.import_meals(
            ctx.actor,
            user_id,
            service.BulkImport(
                meals=rows,
                expected_row_count=args.expected_row_count,
                expected_total_kcal=args.expected_total_kcal,
                dry_run=args.dry_run,
                on_error=args.on_error,
                rows_skipped=args.rows_skipped,
                unmapped_columns=list(args.unmapped_columns),
                source_app=args.source_app,
            ),
        )
        if isinstance(done, service.OverLimit):
            structured = service.serialize_import_result(done.result)
            return _text(structured["warnings"][0], structured)
        carried = any(
            r["status"] in _WROTE and _alcohol(args.meals[int(r["index"])]) > 0
            for r in done.results
        )
        subject = (
            "These rows carry alcohol and it would be saved"
            if done.dry_run
            else "Alcohol saved with these meals"
        )
        text = (
            service.build_summary_text(done)
            + service.import_meal_id_lines(done)
            + goals.alcohol_hidden_note(carried, display.alcohol, subject)
        )
        return _text(text, service.serialize_import_result(done))

    return await ctx.analytics("bulk_import_meals", handle, outcome=_import_outcome)


async def get_meals(args: GetMealsArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        user_id = await ctx.actor_user_id(args.user_id, "read")
        display = await service.display_for(ctx.actor)
        return await service.meals_text(
            ctx.actor, user_id, args.date, args.from_, args.to, display.alcohol
        )

    return await ctx.analytics(
        "get_meals", handle, args={"date": args.date, "from": args.from_, "to": args.to}
    )


async def search_meals(args: SearchMealsArgs) -> object:
    ctx = current_context()
    days = args.days if args.days is not None else 365

    async def handle() -> str:
        user_id = await ctx.actor_user_id(args.user_id, "read")
        return await service.search_text(
            ctx.actor,
            user_id,
            args.queries,
            days,
            args.limit if args.limit is not None else 50,
        )

    return await ctx.analytics("search_meals", handle, args={"days": days})


async def get_nutrition_summary(args: GetNutritionSummaryArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        user_id = await ctx.actor_user_id(args.user_id, "read")
        display = await service.display_for(ctx.actor)
        return await service.summary_result(
            ctx.actor, user_id, args.start_date, args.end_date, display
        )

    return await ctx.analytics(
        "get_nutrition_summary",
        handle,
        args={"start_date": args.start_date, "end_date": args.end_date},
    )


async def get_trends(args: GetTrendsArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        user_id = await ctx.actor_user_id(args.user_id, "read")
        display = await service.display_for(ctx.actor)
        return await service.trends_result(
            ctx.actor, user_id, args.days, args.end_date, display
        )

    return await ctx.analytics(
        "get_trends", handle, args={"days": args.days if args.days is not None else 30}
    )


async def get_meal_patterns(args: GetMealPatternsArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        user_id = await ctx.actor_user_id(args.user_id, "read")
        return await service.patterns_text(ctx.actor, user_id, args.days, args.end_date)

    return await ctx.analytics(
        "get_meal_patterns",
        handle,
        args={"days": args.days if args.days is not None else 30},
    )


async def get_weight_trends(args: GetWeightTrendsArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        user_id = await ctx.actor_user_id(args.user_id, "read")
        return await service.weight_trends_result(
            ctx.actor, user_id, args.days, args.end_date
        )

    return await ctx.analytics(
        "get_weight_trends",
        handle,
        args={"days": args.days if args.days is not None else 30},
    )


async def export_all_data(args: ExportAllDataArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        user_id = await ctx.actor_user_id(args.user_id)
        request = get_http_request()
        settings = request.app.state.settings
        result = await service.export_all_data(
            ctx.actor, user_id, settings.session_secret
        )
        # No link means the account had nothing at all, not even a profile row.
        if result.download_path is None:
            return _text("No data to export yet.")
        url = base_url(request, settings) + result.download_path
        return _text(service.summary_text(result, url))

    return await ctx.analytics("export_all_data", handle)


async def weekly_summary() -> str:
    ctx = current_context()
    user_id = await ctx.actor_user_id(None, "read")
    display = await service.display_for(ctx.actor)
    return await service.weekly_summary_text(ctx.actor, user_id, display.alcohol)


def register(mcp: FastMCP) -> None:
    meal_logged = widget_meta("meal-logged")
    mcp.add_tool(
        LOG_MEAL_SPEC.tool(
            LogMealArgs, log_meal, widget_meta=meal_logged, widget_needs_goals=True
        )
    )
    mcp.add_tool(
        START_MEAL_IMPORT_SPEC.tool(
            StartMealImportArgs,
            start_meal_import,
            widget_meta=widget_meta("import-meals"),
        )
    )
    mcp.add_tool(BULK_IMPORT_MEALS_SPEC.tool(BulkImportMealsArgs, bulk_import_meals))
    mcp.add_tool(GET_MEALS_SPEC.tool(GetMealsArgs, get_meals))
    mcp.add_tool(SEARCH_MEALS_SPEC.tool(SearchMealsArgs, search_meals))
    mcp.add_tool(
        GET_NUTRITION_SUMMARY_SPEC.tool(
            GetNutritionSummaryArgs,
            get_nutrition_summary,
            widget_meta=widget_meta("nutrition-summary"),
        )
    )
    mcp.add_tool(DELETE_MEAL_SPEC.tool(DeleteMealArgs, delete_meal))
    mcp.add_tool(
        UPDATE_MEAL_SPEC.tool(
            UpdateMealArgs,
            update_meal,
            widget_meta=meal_logged,
            widget_needs_goals=True,
        )
    )
    mcp.add_tool(
        GET_TRENDS_SPEC.tool(
            GetTrendsArgs, get_trends, widget_meta=widget_meta("trends")
        )
    )
    mcp.add_tool(GET_MEAL_PATTERNS_SPEC.tool(GetMealPatternsArgs, get_meal_patterns))
    mcp.add_tool(EXPORT_ALL_DATA_SPEC.tool(ExportAllDataArgs, export_all_data))
    mcp.add_tool(
        GET_WEIGHT_TRENDS_SPEC.tool(
            GetWeightTrendsArgs,
            get_weight_trends,
            widget_meta=widget_meta("weight-trends"),
        )
    )
    text_resource(
        mcp,
        "nutrition://weekly-summary",
        name="weekly-summary",
        title="Weekly Nutrition Summary",
        description=(
            "Rolling 7-day digest: logged-day count, daily averages vs targets, and "
            "the best/roughest day of the week. Good to pull at the start of a chat "
            "for proactive check-ins."
        ),
        read=weekly_summary,
    )
