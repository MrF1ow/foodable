"""The recipe tools: thin adapters over the recipe services (``mcp/tools/recipes.ts``,
``plan.ts``, ``sharing.ts`` and ``log_recipe_portion`` of ``nutrition.ts``)."""

import math
import re
from collections.abc import Mapping
from typing import Any, cast

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_request
from fastmcp.tools.base import ToolResult

from foodable_api.core import recipe_follow
from foodable_api.core.actor import HouseholdActor
from foodable_api.core.db import run
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.guard import destructive_outcome
from foodable_api.core.js_number import js_json, js_sum
from foodable_api.core.mcp import text_result
from foodable_api.core.origin import base_url
from foodable_api.core.tool_context import current_context, refused
from foodable_api.domains.foods import service as foods
from foodable_api.domains.foods.service import id_tag
from foodable_api.domains.goals import service as goals
from foodable_api.domains.household import service as household
from foodable_api.domains.kitchen import service as kitchen
from foodable_api.domains.nutrition import service as nutrition
from foodable_api.domains.profile import service as profile
from foodable_api.domains.recipes import schemas as s
from foodable_api.domains.recipes import service
from foodable_api.domains.recipes.service import Db, js

_UUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z",
    re.IGNORECASE | re.ASCII,
)


def _on_similar(on_similar: str | None, new_food: bool | None) -> Any:
    """``onSimilarFor``: ``new_food`` creates; otherwise ask unless told."""
    if new_food is True:
        return "create"
    return on_similar or "ask"


def _set(args: Any, name: str) -> bool:
    return name in args.model_fields_set


def _amount_text(ingredient: service.Ingredient) -> str:
    """``recipeIngredientAmountText``."""
    if ingredient.quantity is None:
        note = service.js_trim(ingredient.note) if ingredient.note else ""
        return note or "to taste"
    return f"{js(ingredient.quantity.amount)} {ingredient.quantity.unit}"


# ---- recipes


async def list_recipes(args: s.ListRecipesArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        filter_on = (
            bool(args.tag and service.js_trim(args.tag))
            or args.can_make_now is True
            or bool(args.safe_for)
            or bool(args.verification)
            or bool(args.filters)
            or bool(args.query and service.js_trim(args.query))
        )
        f: service.RecipeListFilter | None = None
        if filter_on:
            safe_for = None
            if args.safe_for:
                member_id = await ctx.require_household_member_id(args.safe_for)
                safe_for = await service.safe_for_member(
                    Db(ctx.actor), household_id, member_id
                )
            favourites: list[str] = []
            if args.filters and "favourites" in args.filters:
                me = await ctx.caller_actor()
                favourites = await Db(ctx.actor).list_favourites(
                    household_id, me.user_id
                )
            f = service.RecipeListFilter(
                tag=args.tag,
                can_make_now=args.can_make_now is True,
                safe_for=safe_for,
                verification=args.verification,
                filters=tuple(args.filters or ()),
                query=args.query,
                favourite_ids=frozenset(favourites),
            )
        text, payload = await service.list_recipes_read(ctx.actor, household_id, f)
        return text_result(text, payload)

    return await ctx.analytics("list_recipes", handle)


async def get_recipe(args: s.GetRecipeArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        me = await ctx.caller_actor()
        member_id = (
            await ctx.require_household_member_id(args.member_id)
            if args.member_id
            else me.user_id
        ).lower()
        text, payload = await service.get_recipe_read(
            ctx.actor, me.household_id, args.id, member_id
        )
        return text_result(text, payload)

    return await ctx.analytics("get_recipe", handle)


async def create_recipe(args: s.CreateRecipeArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        me = await ctx.caller_actor()
        recipe = await service.create_recipe(
            Db(ctx.actor),
            household_id=me.household_id,
            creator_id=me.user_id,
            name=args.name,
            yield_portions=args.yield_portions,
            instructions=args.instructions,
            source_url=args.source_url,
            tags=args.tags,
            notes=args.notes,
            prep_minutes=args.prep_minutes,
            cook_minutes=args.cook_minutes,
        )
        return text_result(
            f"Created {recipe.name} yield {js(recipe.yield_portions)}{id_tag(recipe.id)}",
            service.recipe_fields(recipe),
        )

    return await ctx.analytics("create_recipe", handle)


async def update_recipe(args: s.UpdateRecipeArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        patch = {
            name: getattr(args, name)
            for name in (
                "name",
                "yield_portions",
                "instructions",
                "source_url",
                "tags",
                "notes",
                "prep_minutes",
                "cook_minutes",
            )
            if _set(args, name)
        }
        recipe = await service.update_recipe(
            Db(ctx.actor), household_id, args.id, **patch
        )
        return text_result(f"Updated {recipe.name}", service.recipe_fields(recipe))

    return await ctx.analytics("update_recipe", handle)


async def delete_recipe(args: s.DeleteRecipeArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        me = await ctx.caller_actor()
        return await service.delete_recipe_as_agent(ctx.caller, me, args.id)

    return await ctx.analytics("delete_recipe", handle, outcome=destructive_outcome)


async def discard_recipe_draft(args: s.DiscardRecipeDraftArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        me = await ctx.caller_actor()
        return await service.discard_draft_as_agent(ctx.caller, me, args.recipe_id)

    return await ctx.analytics(
        "discard_recipe_draft", handle, outcome=destructive_outcome
    )


# ---- imports: text, the check, save


async def import_recipe_from_text(args: s.ImportRecipeFromTextArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        me = await ctx.caller_actor()
        config = await household.config_wire(ctx.actor, me.household_id)
        places = config["recipe_search_places"]
        try:
            result = await service.import_recipe_from_text(
                ctx.actor,
                household_id=me.household_id,
                creator_id=me.user_id,
                text=args.text,
                instructions=args.instructions,
                instructions_given=_set(args, "instructions"),
                source_url=args.source_url,
                name=args.name,
                yield_portions=args.yield_portions,
                lines=[
                    service.ImportLine(
                        name=line.name,
                        amount=line.amount,
                        unit=line.unit,
                        note=line.note,
                        food_id=line.food_id,
                        barcode=line.barcode,
                        new_food=line.new_food,
                    )
                    for line in args.ingredients or []
                ],
                tags=args.tags,
                notes=args.notes,
                prep_minutes=args.prep_minutes,
                cook_minutes=args.cook_minutes,
                on_similar=_on_similar(args.on_similar, None),
            )
        except foods.SimilarFoodsError as err:
            return text_result(
                foods.similar_foods_text(err.entries),
                {
                    "status": "similar_foods",
                    "similar_foods": foods.similar_foods_wire(err.entries),
                    "recipe": None,
                    "ingredients": [],
                    "recipe_search_places": places,
                    "verification": None,
                    "problems": [],
                    "mention_warnings": [],
                    **service.draft_wire(None, [], None),
                },
            )
        db = Db(ctx.actor)
        warnings = await service.mention_warnings_by_id(
            db, me.household_id, result.recipe.id
        )
        draft = service.draft_wire(
            result.verification, result.problems, result.recipe.draft_expires_at
        )
        payload = js_json(
            {
                "status": "ok",
                "similar_foods": [],
                "recipe": service.recipe_fields(result.recipe),
                "ingredients": [
                    {
                        "id": i.id,
                        "food_id": i.food_id,
                        "display_name": i.display_name,
                        "amount": i.quantity.amount if i.quantity else None,
                        "unit": i.quantity.unit if i.quantity else None,
                        "note": i.note,
                        "missing": result.gaps.get(i.id, []),
                    }
                    for i in result.ingredients
                ],
                "recipe_search_places": places,
                "verification": result.verification,
                "problems": service.problems_wire(result.problems),
                "mention_warnings": service.mention_warnings_wire(warnings),
                **draft,
            }
        )
        rows: list[str] = []
        for row in payload["ingredients"]:
            amount = (
                f"{js(row['amount'])} {row['unit']}"
                if row["amount"] is not None and row["unit"]
                else (service.js_trim(row["note"]) if row["note"] else "") or "to taste"
            )
            missing = f" missing {', '.join(row['missing'])}" if row["missing"] else ""
            food = id_tag(row["food_id"], "food_id") if row["food_id"] else ""
            rows.append(
                f"{row['display_name']} {amount}{missing}"
                f"{id_tag(row['id'], 'ingredient_id')}{food}"
            )
        search = (
            f"\nSearch places: {', '.join(p['name'] for p in places)}" if places else ""
        )
        problems = (
            "\nProblems:\n" + "\n".join(f"- {p.message}" for p in result.problems)
            if result.problems
            else ""
        )
        text = (
            f"Imported {result.recipe.name} as a draft{id_tag(result.recipe.id)}\n"
            + "\n".join(rows)
            + search
            + problems
            + await service.draft_text(ctx.actor, draft, me.household_id)
            + service.mention_warnings_text(warnings)
        )
        return text_result(text, payload)

    return await ctx.analytics("import_recipe_from_text", handle)


def _import_url_outcome(result: object) -> tuple[bool, str | None]:
    structured = getattr(result, "structured_content", None)
    status = (
        cast("dict[str, Any]", structured).get("status")
        if isinstance(structured, dict)
        else None
    )
    return service.import_analytics_outcome(status)


async def import_recipe_from_url(args: s.ImportRecipeFromUrlArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        me = await ctx.caller_actor()
        config = await household.config_wire(ctx.actor, me.household_id)
        reader_enabled = await service.recipe_link_reader_enabled(me.household_id)
        if service.link_import_paused(args.text, reader_enabled):
            paused: dict[str, Any] = {
                **service.import_outcome_wire(service.paused_import_outcome(args.url)),
                "message": service.RECIPE_LINK_READER_PAUSED_AGENT_MESSAGE,
                "mention_warnings": [],
                **service.draft_wire(None, [], None),
            }
            return text_result(
                service.RECIPE_LINK_READER_PAUSED_AGENT_MESSAGE, js_json(paused)
            )
        outcome = await service.import_recipe_from_url(
            ctx.actor,
            household_id=me.household_id,
            creator_id=me.user_id,
            url=args.url,
            fetcher=await service.recipe_import_fetcher(me.household_id),
            readers=config["preferences"]["social_readers"],
            text=args.text,
            credit=args.credit,
            text_origin="pasted",
            retry=args.retry is True,
        )
        # A duplicate points at a recipe already there, whose warnings are as live
        # as a fresh import's.
        warnings = (
            await service.mention_warnings_by_id(
                Db(ctx.actor), me.household_id, outcome.recipe_id
            )
            if outcome.recipe_id is not None
            and outcome.status in ("imported", "unverified_needs_review", "duplicate")
            else []
        )
        payload = js_json(
            {
                **service.import_outcome_wire(outcome),
                "mention_warnings": service.mention_warnings_wire(warnings),
                **service.draft_wire(
                    outcome.verification, outcome.problems, outcome.draft_expires_at
                ),
            }
        )
        text = (
            payload["message"]
            + (id_tag(outcome.recipe_id, "recipe_id") if outcome.recipe_id else "")
            + service.problem_ingredient_tags(outcome.problems)
            + await service.draft_text(ctx.actor, payload, me.household_id)
            + service.mention_warnings_text(warnings)
        )
        return text_result(text, payload)

    return await ctx.analytics(
        "import_recipe_from_url", handle, outcome=_import_url_outcome
    )


async def verify_recipe(args: s.VerifyRecipeArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        me = await ctx.caller_actor()
        db = Db(ctx.actor)
        recipe = await db.get_recipe(me.household_id, args.recipe_id)
        if recipe is None:
            return text_result(
                "Unknown recipe.",
                {
                    "status": "not_found",
                    "recipe_id": args.recipe_id,
                    "verification": None,
                    "problems": [],
                    "mention_warnings": [],
                    **service.draft_wire(None, [], None),
                },
            )
        if args.resolved_lines:
            problems, verification, _removed = await service.resolve_unresolved_lines(
                db, me.household_id, args.recipe_id, args.resolved_lines
            )
        else:
            problems, verification = await service.recheck_recipe(
                db, me.household_id, args.recipe_id
            )
        warnings = await service.mention_warnings_by_id(
            db, me.household_id, args.recipe_id
        )
        draft = service.draft_wire(verification, problems, recipe.draft_expires_at)
        payload = {
            "status": verification,
            "recipe_id": args.recipe_id,
            "verification": verification,
            "problems": service.problems_wire(problems),
            "mention_warnings": service.mention_warnings_wire(warnings),
            **draft,
        }
        found = " ".join(p.message for p in problems)
        if not problems:
            head = f"{recipe.name} passed the check."
        elif verification != "unverified":
            head = f"{recipe.name} is saved and stays saved. The check found: {found}"
        else:
            n = len(problems)
            head = (
                f"{recipe.name} is still a draft ({n} problem{'' if n == 1 else 's'}): "
                f"{found}"
            )
        text = (
            head
            + await service.draft_text(ctx.actor, draft, me.household_id)
            + service.mention_warnings_text(warnings)
            + service.problem_ingredient_tags(problems)
        )
        return text_result(text, payload)

    return await ctx.analytics("verify_recipe", handle)


async def save_recipe(args: s.SaveRecipeArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        await ctx.require_can("recipe.edit")
        household_id = await ctx.caller_household_id()
        saved, already, problems, recipe = await service.save_recipe_draft(
            Db(ctx.actor), household_id, args.recipe_id
        )
        payload = {
            "status": "already_saved" if already else "saved" if saved else "not_ready",
            "recipe_id": recipe.id,
            "recipe_name": recipe.name,
            "verification": "verified" if saved else "unverified",
            "problems": service.problems_wire(problems),
        }
        if already:
            text = f"{recipe.name} is already saved."
        elif saved:
            text = f"Saved {recipe.name}. It is a household recipe now."
        else:
            text = (
                f"{recipe.name} is not saved: it is still a draft. Fix these first:\n"
                + "\n".join(f"- {p.message}" for p in problems)
                + service.problem_ingredient_tags(problems)
            )
        return text_result(text, payload)

    return await ctx.analytics("save_recipe", handle)


# ---- ingredients


async def add_recipe_ingredient(args: s.AddRecipeIngredientArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        db = Db(ctx.actor)
        try:
            if args.food_id:
                ingredient = await service.add_ingredient_by_id(
                    db,
                    household_id,
                    args.recipe_id,
                    args.food_id,
                    amount=args.amount,
                    unit=args.unit,
                )
            elif args.barcode:
                filled: list[str] = []
                try:
                    ingredient = await service.add_ingredient_by_barcode(
                        db,
                        household_id,
                        args.recipe_id,
                        args.barcode,
                        amount=args.amount,
                        unit=args.unit,
                        filled=filled,
                    )
                finally:
                    # What Open Food Facts filled moves the other recipes' meals.
                    await recipe_follow.after_food_write(
                        ctx.actor, household_id, filled
                    )
            else:
                ingredient = await service.add_manual_ingredient(
                    db,
                    household_id,
                    args.recipe_id,
                    args.name or "",
                    amount=args.amount,
                    unit=args.unit,
                    on_similar=_on_similar(args.on_similar, args.new_food),
                )
        except foods.SimilarFoodsError as err:
            return text_result(
                foods.similar_foods_text(err.entries),
                {
                    "status": "similar_foods",
                    "similar_foods": foods.similar_foods_wire(err.entries),
                    "ingredient": None,
                },
            )
        q = ingredient.quantity
        return text_result(
            f"Added {ingredient.display_name} {_amount_text(ingredient)}"
            f"{id_tag(ingredient.id, 'ingredient_id')}"
            f"{id_tag(ingredient.food_id, 'food_id') if ingredient.food_id and not args.food_id else ''}",
            js_json(
                {
                    "status": "ok",
                    "similar_foods": [],
                    "ingredient": {
                        "id": ingredient.id,
                        "food_id": ingredient.food_id,
                        "display_name": ingredient.display_name,
                        "amount": q.amount if q else None,
                        "unit": q.unit if q else None,
                        "note": ingredient.note,
                    },
                }
            ),
        )

    return await ctx.analytics("add_recipe_ingredient", handle)


async def update_recipe_ingredient(args: s.UpdateRecipeIngredientArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        household_id = await ctx.caller_household_id()
        patch: dict[str, Any] = {}
        if _set(args, "amount"):
            patch["amount"] = args.amount
        if _set(args, "note"):
            patch["note"] = args.note
        ingredient = await service.edit_recipe_ingredient(
            Db(ctx.actor),
            household_id,
            args.recipe_id,
            args.ingredient_id,
            unit=args.unit,
            food_id=args.food_id or None,
            **patch,
        )
        note = (
            f" ({ingredient.note})"
            if ingredient.note and ingredient.quantity is not None
            else ""
        )
        return f"Updated {ingredient.display_name} {_amount_text(ingredient)}{note}"

    return await ctx.analytics("update_recipe_ingredient", handle)


async def remove_recipe_ingredient(args: s.RemoveRecipeIngredientArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        return await service.remove_ingredient_as_agent(
            ctx.caller, args.recipe_id, args.ingredient_id
        )

    return await ctx.analytics(
        "remove_recipe_ingredient", handle, outcome=destructive_outcome
    )


async def reorder_recipe_ingredients(args: s.ReorderRecipeIngredientsArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        household_id = await ctx.caller_household_id()
        rows = await service.reorder_recipe_ingredients(
            Db(ctx.actor), household_id, args.recipe_id, args.ingredient_ids
        )
        return "\n".join(f"{r.sort_order + 1}. {r.display_name}" for r in rows)

    return await ctx.analytics("reorder_recipe_ingredients", handle)


# ---- cooking and eating


async def add_recipe_to_grocery(args: s.AddRecipeToGroceryArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        # Versions and portions are keyed by the stored (lower case) id.
        member_ids = [
            (await ctx.require_household_member_id(m)).lower()
            for m in args.member_ids or []
        ]
        try:
            result = await service.add_recipe_to_grocery_for_members(
                ctx.actor,
                household_id=household_id,
                recipe_id=args.recipe_id,
                store_id=args.store_id,
                member_ids=member_ids,
                total_portions=args.total_portions,
            )
        except service.RecipeUnverifiedError as err:
            raise ValueError(str(err)) from err
        added = {line.display_name: line for line in result.added}

        def q(value: service.Quantity | None) -> dict[str, Any] | None:
            return (
                None if value is None else {"amount": value.amount, "unit": value.unit}
            )

        remainder: list[dict[str, Any]] = [
            {
                "display_name": line.display_name,
                "skipped": line.skipped,
                "unmeasured": line.unmeasured,
                "need": q(line.need),
                "remainder": q(line.remainder),
                "note": added[line.display_name].note
                if line.display_name in added
                else None,
            }
            for line in result.plan
        ]
        n = result.total_portions
        text = [f"For {js(n)} portion{'' if n == 1 else 's'}:"]
        for row in remainder:
            if row["unmeasured"] and row["note"]:
                skipped = " (skipped)" if row["skipped"] else ""
                text.append(f"{row['display_name']} · {row['note']}{skipped}")
            elif row["skipped"] or row["remainder"] is None:
                text.append(f"{row['display_name']} skipped")
            else:
                text.append(
                    f"{row['display_name']} remainder "
                    f"{js(row['remainder']['amount'])} {row['remainder']['unit']}"
                )
        return text_result(
            "\n".join(text),
            js_json({"total_portions": n, "remainder": remainder}),
        )

    return await ctx.analytics("add_recipe_to_grocery", handle)


async def cook_recipe(args: s.CookRecipeArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        deduct_stock = args.deduct_stock is not False
        log_meals = args.log_meals is not False
        portions: list[service.MemberPortion] = []
        for row in args.portions_by_member or []:
            # Any member of the household may be named: a cook with logging on
            # logs each one's meal, in the cook's own transaction.
            user_id = await ctx.require_household_member_id(row.user_id)
            if not math.isfinite(row.portions) or row.portions <= 0:
                continue
            portions.append(service.MemberPortion(user_id.lower(), row.portions))
        total = service.resolve_total_portions(
            js_sum(p.portions for p in portions), args.total_portions
        )
        try:
            cooked = await service.cook_recipe(
                ctx.actor,
                household_id,
                args.recipe_id,
                total,
                members=portions,
                deduct_stock=deduct_stock,
                log=(
                    service.CookLog(portions, args.meal_type or "dinner")
                    if log_meals and portions
                    else None
                ),
            )
        except (kitchen.StockInputError, service.RecipeUnverifiedError) as err:
            raise ValueError(str(err)) from err
        meal_ids = list(cooked.meal_ids)
        payload = js_json(
            {
                "total_portions": cooked.total_portions,
                "shortfalls": [
                    {
                        "food_id": r.food_id,
                        "display_name": r.display_name,
                        "amount": r.amount,
                        "unit": r.unit,
                    }
                    for r in cooked.shortfalls
                ],
                "meal_ids": meal_ids,
                "unmeasured": [
                    {"food_id": r.food_id, "display_name": r.display_name}
                    for r in cooked.unmeasured
                ],
            }
        )
        shortfall = (
            " Shortfall: "
            + "; ".join(
                f"{r.display_name} {js(r.amount)} {r.unit}"
                f"{id_tag(r.food_id, 'food_id') if r.food_id else ''}"
                for r in cooked.shortfalls
            )
            + "."
            if cooked.shortfalls
            else ""
        )
        unmeasured = (
            " Not deducted (no amount): "
            + ", ".join(
                f"{r.display_name}{id_tag(r.food_id, 'food_id') if r.food_id else ''}"
                for r in cooked.unmeasured
            )
            + "."
            if cooked.unmeasured
            else ""
        )
        n = cooked.total_portions
        logged = (
            f" Logged {len(meal_ids)} meal{'' if len(meal_ids) == 1 else 's'}."
            + "".join(id_tag(i) for i in meal_ids)
            if meal_ids
            else ""
        )
        return text_result(
            f"Cooked {js(n)} portion{'' if n == 1 else 's'}."
            f"{shortfall}{unmeasured}{logged}",
            payload,
        )

    return await ctx.analytics("cook_recipe", handle)


async def log_recipe_for_people(args: s.LogRecipeForPeopleArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        # Ids are checked before any query, so a bad one is told in words and never
        # reaches the database as a failed uuid cast.
        if not service.repo.is_uuid(args.recipe_id):
            raise ApiError(Code.not_found, "Unknown recipe.")
        if args.member_ids is not None and not args.member_ids:
            raise ApiError(
                Code.invalid_input,
                "member_ids must name at least one person; leave it out for everyone.",
            )
        if args.member_ids is not None and not all(
            service.repo.is_uuid(i) for i in args.member_ids
        ):
            raise ApiError(
                Code.invalid_input, "member_ids must be ids from list_members."
            )
        household_id = await ctx.caller_household_id()
        if args.member_ids is None:
            ids = [
                str(m["user_id"]).lower()
                for m in await household.list_members(ctx.actor, household_id)
            ]
        else:
            ids = [
                (await ctx.require_household_member_id(i)).lower()
                for i in args.member_ids
            ]
        saved = (
            {i: args.portions for i in ids}
            if args.portions is not None
            else await service.saved_portions(
                ctx.actor, household_id, args.recipe_id, ids
            )
        )
        logged = await service.log_recipe_for_people(
            ctx.actor,
            household_id,
            args.recipe_id,
            [service.MemberPortion(i, saved[i]) for i in ids],
            day=args.date,
            through=args.through,
            meal_type=args.meal_type,
            submit_key=args.idempotency_key,
        )
        span = (
            f" on {args.date}"
            if args.through is None
            else f" from {args.date} through {args.through}"
        )
        text = (
            f"Logged the recipe{id_tag(args.recipe_id, 'recipe_id')} as "
            f"{args.meal_type} for {len(ids)} "
            f"{'person' if len(ids) == 1 else 'people'}{span}: "
            f"{len(logged.meal_ids)} "
            f"{'meal' if len(logged.meal_ids) == 1 else 'meals'}"
            f"{' (already logged)' if logged.deduplicated else ''}."
        )
        return text_result(
            text,
            {"meal_ids": logged.meal_ids, "log_batch_id": logged.log_batch_id},
        )

    return await ctx.analytics("log_recipe_for_people", handle)


MAX_PORTIONS = 999


async def log_recipe_portion(args: s.LogRecipePortionArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        user_id = await ctx.write_user_id(args.user_id, args.target_member)
        household_id = await ctx.caller_household_id()
        display = await nutrition.display_for(ctx.actor)
        if args.portions > MAX_PORTIONS:
            raise ApiError(
                Code.invalid_input, f"portions must be {MAX_PORTIONS} or less."
            )
        iso, note = await profile.resolve_write_timestamp(
            ctx.actor, user_id, args.logged_at, allow_future=True
        )
        # The snapshot and the insert share one transaction holding the recipe's
        # for-share lock, so a recipe edit lands wholly before or after.
        async with run(ctx.actor):
            computed = await nutrition.meal_write_from_items(
                ctx.actor,
                household_id,
                [
                    nutrition.MealItemSpec(
                        recipe_id=args.recipe_id, portions=args.portions
                    )
                ],
                None,
                user_id,
            )
            logged = await nutrition.log_computed(
                ctx.actor,
                user_id,
                nutrition.MealWrite(
                    description=computed.description,
                    meal_type=args.meal_type or "snack",
                    logged_at=iso,
                    notes=None,
                    idempotency_key=None,
                    **computed.totals,
                    items=computed.items,
                    item_digest=computed.item_digest,
                ),
                args.through,
            )
        meal = logged.meal
        header = (
            "Meal already logged (idempotent retry):"
            if logged.deduplicated
            else "Meal logged:"
        )
        progress = await nutrition.meal_progress(
            ctx.actor, user_id, meal, "logged", display
        )
        alcohol = goals.alcohol_hidden_note(
            (meal.get("alcohol_g") or 0) > 0,
            display.alcohol,
            "Alcohol saved with this meal",
        )
        return text_result(
            f"{header}\n{nutrition.format_meal(meal, display.alcohol)}"
            f"{progress.section}{alcohol}{nutrition.missing_nutrient_note(meal)}"
            f"{note}{computed.unknown_note}{nutrition.range_note(logged)}",
            progress.structured,
        )

    return await ctx.analytics("log_recipe_portion", handle)


# ---- portions and versions


async def set_recipe_portion(args: s.SetRecipePortionArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        household_id = await ctx.caller_household_id()
        member_id = await ctx.require_recipe_person_id(args.member_id)
        portion = await service.set_person_portion(
            Db(ctx.actor), household_id, args.recipe_id, member_id, args.portion_count
        )
        return f"Set portion {js(portion.portion_count)} for {args.member_id}."

    return await ctx.analytics("set_recipe_portion", handle)


async def set_recipe_variant(args: s.SetRecipeVariantArgs) -> object:
    ctx = current_context()

    async def handle() -> str:
        household_id = await ctx.caller_household_id()
        member_id = await ctx.require_recipe_person_id(args.member_id)
        row = await service.set_recipe_variant(
            Db(ctx.actor),
            household_id=household_id,
            recipe_id=args.recipe_id,
            user_id=member_id,
            action=args.action,
            ingredient_id=args.ingredient_id,
            amount=args.amount,
            unit=args.unit,
            food_id=args.food_id,
        )
        await service.resnapshot_after_write(ctx.actor, household_id, [args.recipe_id])
        what = {
            "remove": "leaves it out",
            "add": f"adds {row.display_name}",
            "food": f"uses {row.display_name} instead",
        }.get(row.action, "has its own amount")
        me = await ctx.caller_actor()
        who = (
            "Your version" if member_id == me.user_id else f"The version of {member_id}"
        )
        ingredient = (
            id_tag(row.ingredient_id, "ingredient_id") if row.ingredient_id else ""
        )
        return f"{who} {what}.{ingredient}{id_tag(row.id, 'override_id')}"

    return await ctx.analytics("set_recipe_variant", handle)


async def clear_recipe_variant(args: s.ClearRecipeVariantArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        member_id = await ctx.require_recipe_person_id(args.member_id)
        if args.ingredient_id is not None and service.js_trim(args.ingredient_id) == "":
            raise ValueError(
                "Name the change to clear, or leave ingredient_id out to clear the "
                "whole version."
            )
        me = await ctx.caller_actor()
        cleared = await service.clear_variant_as_agent(
            ctx.caller, me.user_id, args.recipe_id, member_id, args.ingredient_id
        )
        await service.resnapshot_after_write(
            ctx.actor, me.household_id, [args.recipe_id]
        )
        return cleared

    return await ctx.analytics(
        "clear_recipe_variant", handle, outcome=destructive_outcome
    )


# ---- the week plan


async def get_week_plan(args: s.GetWeekPlanArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        text, payload = await service.get_week_plan_read(
            ctx.actor, household_id, args.from_
        )
        return text_result(text, payload)

    return await ctx.analytics("get_week_plan", handle)


async def plan_recipe(args: s.PlanRecipeArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        me = await ctx.caller_actor()
        if not service.repo.is_uuid(args.recipe_id):
            raise ValueError("Recipe not found.")
        recipe = await Db(ctx.actor).get_recipe(me.household_id, args.recipe_id)
        if recipe is None:
            raise ValueError("Recipe not found.")
        # Naming people is a read of their versions: any member may be named.
        member_ids = [
            await ctx.require_household_member_id(i) for i in args.member_ids or []
        ]
        text, payload = await service.plan_recipe_as_tool(
            ctx.actor,
            me,
            recipe_id=args.recipe_id,
            day=args.date,
            slot=args.slot,
            servings=args.servings,
            repeat=args.repeat,
            days=args.days,
            member_ids=member_ids,
        )
        return text_result(text, payload)

    return await ctx.analytics("plan_recipe", handle)


async def unplan_recipe(args: s.UnplanRecipeArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        return await service.unplan_as_agent(ctx.caller, args.plan_id, args.scope)

    return await ctx.analytics("unplan_recipe", handle, outcome=destructive_outcome)


async def update_plan(args: s.UpdatePlanArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        return await service.update_plan_as_agent(
            ctx.caller,
            args.plan_id,
            service.PlanPatch(
                recipe_id=args.recipe_id,
                day=args.date,
                slot=args.slot,
                servings=args.servings,
                repeat=args.repeat,
                days=args.days,
            ),
        )

    return await ctx.analytics("update_plan", handle, outcome=destructive_outcome)


async def add_plan_missing_to_groceries(
    args: s.AddPlanMissingToGroceriesArgs,
) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        text, payload = await service.add_plan_missing_read(
            ctx.actor, household_id, args.from_, args.food_ids
        )
        return text_result(text, payload)

    return await ctx.analytics("add_plan_missing_to_groceries", handle)


# ---- share links (flag mcp-share-links)


def _request_origin() -> str:
    request = get_http_request()
    return base_url(request, request.app.state.settings)


async def create_share_link(args: s.CreateShareLinkArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        # The recipe id is cast to a uuid by Postgres, which fails on anything else.
        if (
            args.kind == "recipe"
            and args.target_id is not None
            and not _UUID.match(args.target_id)
        ):
            raise refused(
                "target_id must be a recipe id (a uuid); find it with list_recipes."
            )
        try:
            link, token = await service.create_share_link(
                Db(ctx.actor),
                household_id=household_id,
                kind=args.kind,
                target_id=args.target_id,
                # A household token has no member behind it.
                created_by=None
                if isinstance(ctx.actor, HouseholdActor)
                else ctx.actor.user_id,
                expires_in_days=args.expires_in_days,
            )
        except service.ShareLinkInputError as err:
            raise refused(str(err)) from None
        url = service.share_link_url(_request_origin(), token)
        expires = (
            f"It expires {link.expires_at}." if link.expires_at else "It never expires."
        )
        text = (
            f"Share link for the {service.SHARE_KIND_LABEL[link.kind]}: {url}\n"
            f"It is shown only now. {expires} Revoke it with revoke_share_link."
            f"{id_tag(link.id)}"
        )
        return text_result(
            text,
            {
                "id": link.id,
                "kind": link.kind,
                "target_id": link.target_id,
                "url": url,
                "created_at": link.created_at,
                "expires_at": link.expires_at,
            },
        )

    return await ctx.analytics("create_share_link", handle)


async def list_share_links(args: s.ListShareLinksArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        links = await service.list_share_links(Db(ctx.actor), household_id)
        members = (
            await household.list_members(ctx.actor, household_id)
            if any(link.created_by is not None for link in links)
            else []
        )
        recipes = (
            await Db(ctx.actor).list_recipes(household_id)
            if any(link.kind == "recipe" for link in links)
            else []
        )
        member_name = {m["user_id"]: m["display_name"] for m in members}
        recipe_name = {r.id: r.name for r in recipes}
        wire = [
            {
                "id": link.id,
                "kind": link.kind,
                "target_id": link.target_id,
                "recipe_name": None
                if link.target_id is None
                else recipe_name.get(link.target_id),
                "created_at": link.created_at,
                "expires_at": link.expires_at,
                "created_by": link.created_by,
                "created_by_name": None
                if link.created_by is None
                else member_name.get(link.created_by),
            }
            for link in links
        ]

        def line(w: dict[str, Any]) -> str:
            if w["recipe_name"]:
                what = f'recipe "{w["recipe_name"]}"'
            elif w["kind"] == "recipe":
                what = "recipe (deleted)"
            else:
                what = "grocery list"
            by = f" by {w['created_by_name']}" if w["created_by_name"] else ""
            expires = (
                f"expires {w['expires_at']}" if w["expires_at"] else "never expires"
            )
            return f"{what}, made {w['created_at']}{by}, {expires}{id_tag(w['id'])}"

        text = (
            "No active share links." if not wire else "\n".join(line(w) for w in wire)
        )
        return text_result(text, {"links": wire})

    return await ctx.analytics("list_share_links", handle)


async def revoke_share_link(args: s.RevokeShareLinkArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        link = await service.revoke_share_link(Db(ctx.actor), household_id, args.id)
        if link is None or link.revoked_at is None:
            raise refused("Share link not found.")
        return text_result(
            f"Revoked the {service.SHARE_KIND_LABEL[link.kind]} share link"
            f"{id_tag(link.id)}. It no longer works.",
            {"id": link.id, "kind": link.kind, "revoked_at": link.revoked_at},
        )

    return await ctx.analytics("revoke_share_link", handle)


def _import_failed(code: str, message: str) -> ToolResult:
    return text_result(
        message,
        {
            "status": "failed",
            "recipe_id": None,
            "recipe_name": None,
            "renamed_from": None,
            "matched": 0,
            "created": 0,
            "ingredients": [],
            "error_code": code,
            "message": message,
        },
    )


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _shared_import_outcome(result: object) -> tuple[bool, str | None]:
    out = cast("Mapping[str, Any]", getattr(result, "structured_content", None) or {})
    if out.get("status") == "imported":
        return True, None
    return False, out.get("error_code") or "unknown"


async def import_shared_recipe(args: s.ImportSharedRecipeArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        url = service.js_trim(args.url) if args.url is not None else ""
        document = args.document or ""
        has_url = url != ""
        has_document = service.js_trim(document) != ""
        if has_url == has_document:
            return _import_failed(
                "invalid_input",
                "Give either a url or a document, not both."
                if has_url
                else "Give a url (a share link) or a document (the recipe's JSON).",
            )
        me = await ctx.caller_actor()
        try:
            result = await service.import_shared_recipe_for_household(
                ctx.actor, me.household_id, me.user_id, url if has_url else document
            )
        except Exception as err:
            failure = service.shared_import_failure(err)
            if failure is None:
                raise
            return _import_failed(*failure)
        renamed = (
            ""
            if result.renamed_from is None
            else f' It was saved as "{result.recipe.name}" because the household '
            f'already has "{result.renamed_from}".'
        )
        message = (
            f'Imported "{result.recipe.name}" as a recipe'
            f"{id_tag(result.recipe.id, 'recipe_id')}: "
            f"{_plural(result.matched, 'ingredient', 'ingredients')} matched foods "
            "the household already had, "
            f"{_plural(result.created, 'ingredient', 'ingredients')} added as new "
            f"foods.{renamed}"
        )
        return text_result(
            message,
            {
                "status": "imported",
                "recipe_id": result.recipe.id,
                "recipe_name": result.recipe.name,
                "renamed_from": result.renamed_from,
                "matched": result.matched,
                "created": result.created,
                "ingredients": [
                    {"name": line.name, "food_id": line.food_id, "status": line.status}
                    for line in result.ingredients
                ],
                "error_code": None,
                "message": message,
            },
        )

    return await ctx.analytics(
        "import_shared_recipe", handle, outcome=_shared_import_outcome
    )


def register(mcp: FastMCP) -> None:
    mcp.add_tool(
        s.GET_WEEK_PLAN_SPEC.tool(
            s.GetWeekPlanArgs, get_week_plan, widget_meta=s.widget_meta("week-plan")
        )
    )
    mcp.add_tool(s.PLAN_RECIPE_SPEC.tool(s.PlanRecipeArgs, plan_recipe))
    mcp.add_tool(s.UNPLAN_RECIPE_SPEC.tool(s.UnplanRecipeArgs, unplan_recipe))
    mcp.add_tool(s.UPDATE_PLAN_SPEC.tool(s.UpdatePlanArgs, update_plan))
    mcp.add_tool(
        s.ADD_PLAN_MISSING_TO_GROCERIES_SPEC.tool(
            s.AddPlanMissingToGroceriesArgs, add_plan_missing_to_groceries
        )
    )
    mcp.add_tool(
        s.ADD_RECIPE_TO_GROCERY_SPEC.tool(
            s.AddRecipeToGroceryArgs, add_recipe_to_grocery
        )
    )
    mcp.add_tool(
        s.IMPORT_RECIPE_FROM_TEXT_SPEC.tool(
            s.ImportRecipeFromTextArgs, import_recipe_from_text
        )
    )
    mcp.add_tool(
        s.IMPORT_RECIPE_FROM_URL_SPEC.tool(
            s.ImportRecipeFromUrlArgs, import_recipe_from_url
        )
    )
    mcp.add_tool(s.VERIFY_RECIPE_SPEC.tool(s.VerifyRecipeArgs, verify_recipe))
    mcp.add_tool(s.SAVE_RECIPE_SPEC.tool(s.SaveRecipeArgs, save_recipe))
    mcp.add_tool(s.LIST_RECIPES_SPEC.tool(s.ListRecipesArgs, list_recipes))
    mcp.add_tool(s.COOK_RECIPE_SPEC.tool(s.CookRecipeArgs, cook_recipe))
    mcp.add_tool(
        s.LOG_RECIPE_FOR_PEOPLE_SPEC.tool(
            s.LogRecipeForPeopleArgs, log_recipe_for_people
        )
    )
    mcp.add_tool(
        s.LOG_RECIPE_PORTION_SPEC.tool(
            s.LogRecipePortionArgs,
            log_recipe_portion,
            widget_meta=s.widget_meta("meal-logged"),
            widget_needs_goals=True,
        )
    )
    mcp.add_tool(
        s.GET_RECIPE_SPEC.tool(
            s.GetRecipeArgs, get_recipe, widget_meta=s.widget_meta("recipe-card")
        )
    )
    mcp.add_tool(s.CREATE_RECIPE_SPEC.tool(s.CreateRecipeArgs, create_recipe))
    mcp.add_tool(s.UPDATE_RECIPE_SPEC.tool(s.UpdateRecipeArgs, update_recipe))
    mcp.add_tool(s.DELETE_RECIPE_SPEC.tool(s.DeleteRecipeArgs, delete_recipe))
    mcp.add_tool(
        s.DISCARD_RECIPE_DRAFT_SPEC.tool(s.DiscardRecipeDraftArgs, discard_recipe_draft)
    )
    mcp.add_tool(
        s.ADD_RECIPE_INGREDIENT_SPEC.tool(
            s.AddRecipeIngredientArgs, add_recipe_ingredient
        )
    )
    mcp.add_tool(
        s.UPDATE_RECIPE_INGREDIENT_SPEC.tool(
            s.UpdateRecipeIngredientArgs, update_recipe_ingredient
        )
    )
    mcp.add_tool(
        s.REMOVE_RECIPE_INGREDIENT_SPEC.tool(
            s.RemoveRecipeIngredientArgs, remove_recipe_ingredient
        )
    )
    mcp.add_tool(
        s.REORDER_RECIPE_INGREDIENTS_SPEC.tool(
            s.ReorderRecipeIngredientsArgs, reorder_recipe_ingredients
        )
    )
    mcp.add_tool(
        s.SET_RECIPE_PORTION_SPEC.tool(s.SetRecipePortionArgs, set_recipe_portion)
    )
    mcp.add_tool(
        s.SET_RECIPE_VARIANT_SPEC.tool(s.SetRecipeVariantArgs, set_recipe_variant)
    )
    mcp.add_tool(
        s.CLEAR_RECIPE_VARIANT_SPEC.tool(s.ClearRecipeVariantArgs, clear_recipe_variant)
    )
    mcp.add_tool(
        s.CREATE_SHARE_LINK_SPEC.tool(
            s.CreateShareLinkArgs, create_share_link, gate="mcp-share-links"
        )
    )
    mcp.add_tool(
        s.LIST_SHARE_LINKS_SPEC.tool(
            s.ListShareLinksArgs, list_share_links, gate="mcp-share-links"
        )
    )
    mcp.add_tool(
        s.REVOKE_SHARE_LINK_SPEC.tool(
            s.RevokeShareLinkArgs, revoke_share_link, gate="mcp-share-links"
        )
    )
    mcp.add_tool(
        s.IMPORT_SHARED_RECIPE_SPEC.tool(
            s.ImportSharedRecipeArgs, import_shared_recipe, gate="mcp-share-links"
        )
    )
