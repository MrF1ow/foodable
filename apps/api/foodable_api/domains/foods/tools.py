"""The foods tools: thin adapters over ``service`` (``mcp/tools/food.ts``,
``product-score.ts`` and the usuals tools of ``grocery.ts``)."""

from typing import Any

from fastmcp import FastMCP
from fastmcp.tools.base import ToolResult
from mcp_types import TextContent

from foodable_api.core import food_source, recipe_follow
from foodable_api.core.actor import UserActor
from foodable_api.core.analytics import categorize_error
from foodable_api.core.db import run
from foodable_api.core.dismissals import (
    capture_dismissals,
    dismissed_key_set,
    dismissed_on,
    list_for_household,
)
from foodable_api.core.guard import (
    DestructiveWrite,
    Refused,
    SnapshotRecorder,
    destructive_outcome,
    run_destructive,
    with_undo,
)
from foodable_api.core.js_number import math_round, to_fixed
from foodable_api.core.js_text import js_trim
from foodable_api.core.notify import Notify, NotifyQueue, notifier_for
from foodable_api.core.tool_context import ToolContext, current_context
from foodable_api.domains.foods import service
from foodable_api.domains.foods.repository import FoodLock, FoodsStore
from foodable_api.domains.foods.schemas import (
    CONVERT_QUANTITY_SPEC,
    GET_FOOD_SPEC,
    LINK_PRODUCT_SPEC,
    LIST_USUALS_SPEC,
    LOOKUP_BARCODE_SPEC,
    MERGE_FOODS_SPEC,
    PRODUCT_SCORE_META,
    RATE_PRODUCT_SPEC,
    REMOVE_USUAL_SPEC,
    RESTOCK_NUDGE_META,
    SEARCH_FOOD_SPEC,
    SET_USUAL_PRODUCT_SPEC,
    UPSERT_FOOD_SPEC,
    ConvertQuantityArgs,
    GetFoodArgs,
    LinkProductArgs,
    ListUsualsArgs,
    LookupBarcodeArgs,
    MergeFoodsArgs,
    RateProductArgs,
    RemoveUsualArgs,
    SearchFoodArgs,
    SetUsualProductArgs,
    UpsertFoodArgs,
)
from foodable_api.domains.household import service as household
from foodable_api.domains.kitchen import service as kitchen
from foodable_api.domains.profile import service as profile
from foodable_api.domains.recipes import service as recipes

_GRAMS_PER_DRINK = {"us": 14.0, "uk": 7.893}
_DRINK_LABEL = {"us": "US drinks", "uk": "UK units"}


def _text(text: str, structured: Any = None) -> ToolResult:
    return ToolResult(content=[TextContent(text=text)], structured_content=structured)


async def _alcohol_unit(ctx: ToolContext) -> str | None:
    """The drink unit of the token's own person when they track alcohol (the
    household token tracks nothing)."""
    actor = ctx.actor
    if not isinstance(actor, UserActor):
        return None
    found = await profile.get_profile(actor, actor.user_id)
    if not profile.alcohol_enabled_of(found):
        return None
    return profile.drink_unit_of(found) or "us"


def format_alcohol(grams: float, unit: str) -> str:
    rounded = math_round(grams * 10) / 10
    drinks = to_fixed(grams / _GRAMS_PER_DRINK[unit], 1)
    return f"{service.js(rounded)} g ({drinks} {_DRINK_LABEL[unit]})"


def _alcohol_line(grams: Any, unit: str | None) -> str | None:
    if unit is None or grams is None:
        return None
    return format_alcohol(float(grams), unit)


async def search_food(args: SearchFoodArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        async with run(ctx.actor) as tx:
            # householdFoodNames: the fridge's item names, then the saved
            # recipes' ingredient names.
            names = [
                *await kitchen.fridge_item_names(tx, household_id),
                *await recipes.saved_ingredient_names(tx, household_id),
            ]
        off_hits: list[dict[str, Any]] = []
        not_ready = False
        failed = False
        try:
            off_hits = await food_source.search_foods_by_name(args.query, names)
        except food_source.OffCopyNotReadyError:
            not_ready = True
        except Exception:  # a timeout or database error: household foods only
            failed = True
        async with run(ctx.actor) as tx:
            foods = await service.search_food_catalog(
                FoodsStore(tx), household_id, args.query, off_hits
            )
        text = (
            f'No foods found for "{args.query}".'
            if not foods
            else "\n".join(service.format_search_hit(hit) for hit in foods)
        )
        if not_ready:
            text += (
                "\nThe product database is still loading; these are "
                "household foods only."
            )
        elif failed:
            text += (
                "\nThe product database could not be read just now; these are "
                "household foods only."
            )
        if any(str(hit.get("source") or "").startswith("off:") for hit in foods):
            text += "\nProduct data from Open Food Facts (ODbL), openfoodfacts.org"
        return _text(text, {"foods": foods})

    return await ctx.analytics("search_food", handle)


async def get_food(args: GetFoodArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        actor = ctx.actor
        async with run(actor) as tx:
            dismissed = dismissed_key_set(await list_for_household(tx, household_id))
            # The score is the caller's own (a household token has none: the
            # household's default), as ``rate_product`` weighs it.
            weights = (
                await service.resolved_score_settings(
                    tx,
                    household_id,
                    actor.user_id if isinstance(actor, UserActor) else None,
                )
            ).weights
            payload = await service.get_food_payload(
                FoodsStore(tx), household_id, args.food_id, dismissed, weights
            )
        return _text(service.get_food_text(payload), payload)

    return await ctx.analytics("get_food", handle)


async def convert_quantity(args: ConvertQuantityArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        async with run(ctx.actor) as tx:
            payload = await service.convert_quantity_payload(
                FoodsStore(tx),
                household_id,
                args.amount,
                args.unit,
                args.to_unit,
                args.food_id,
            )
        return _text(payload["message"], payload)

    return await ctx.analytics("convert_quantity", handle)


def _upsert_patch(args: UpsertFoodArgs) -> service.FoodPatch:
    patch = service.FoodPatch()
    for key in (
        "name",
        "brand",
        "default_unit",
        "grams_per_each",
        "grams_per_ml",
        "calories",
        "protein_g",
        "carbs_g",
        "fat_g",
        "fiber_g",
        "sugar_g",
        "alcohol_g",
        "caffeine_mg",
        "nutrition_source",
        "allergens",
        "aliases",
        "archived",
    ):
        if args.given(key):
            setattr(patch, key, getattr(args, key))
    return patch


def _usual_purchase(
    store_given: bool,
    store_id: str | None,
    amount_given: bool,
    amount: float | None,
    unit: str | None,
) -> service.UsualPurchase | None:
    if not store_given and not amount_given:
        return None
    purchase = service.UsualPurchase()
    if store_given:
        purchase.usual_store_id = store_id
    if amount_given:
        purchase.usual_amount = (amount, unit)
    return purchase


class _GuardNeededError(Exception):
    """The upsert archives a food or takes off an allergen or alias: it runs again
    through the guard."""


async def _record_upsert(
    rec: SnapshotRecorder,
    store: FoodsStore,
    household_id: str,
    food: service.Food,
    patch: service.FoodPatch,
    barcode: str | None,
) -> None:
    """Every row an upsert that takes something away changes, before it runs: the
    food, the foods an archive unlinks (its products, its plain food's usual
    product) and the dismissals it clears, its aliases and a barcode it gains."""
    listed = await service.list_foods(store, household_id)
    linked = [
        r.id
        for r in listed
        if r.generic_food_id == food.id or r.id == food.generic_food_id
    ]
    await rec.capture_by_ids(
        "foods", list(dict.fromkeys([food.id, *linked])), "updated"
    )
    if patch.given("archived") and patch.archived is True and food.archived_at is None:
        # Archiving clears the dismissed notices on the food.
        on_food = dismissed_on("food", [food.id])
        await capture_dismissals(
            rec, household_id, lambda d: on_food(d) or d.related_key == food.id
        )

    def key(value: str) -> dict[str, str]:
        return {"household_id": household_id, "alias": value}

    if patch.given("aliases") and patch.aliases is not None:
        existing = await store.list_aliases(household_id, food.id)
        kept = service.kept_aliases(food, patch)
        await rec.capture_by_keys(
            "food_aliases", [key(a) for a in existing if a in kept], "updated"
        )
        await rec.capture_by_keys(
            "food_aliases", [key(a) for a in existing if a not in kept], "deleted"
        )
        rec.inserted_keys(
            "food_aliases", [key(a) for a in sorted(kept) if a not in existing]
        )
    if barcode:
        owner = await store.get_barcode_food_id(household_id, barcode)
        barcode_key = {"household_id": household_id, "barcode": barcode}
        if owner is None:
            rec.inserted_keys("food_barcodes", [barcode_key])
        elif owner != food.id:
            await rec.capture_by_keys("food_barcodes", [barcode_key], "updated")


def _upsert_summary(name: str, patch: service.FoodPatch) -> str:
    if patch.given("archived") and patch.archived is True:
        return f"Deleted {name}"
    changed = [
        label
        for key, label in (("allergens", "allergens"), ("aliases", "aliases"))
        if patch.given(key) and getattr(patch, key) is not None
    ]
    return f"Changed the {' and '.join(changed)} of {name}"


async def _upsert(
    store: FoodsStore,
    household_id: str,
    args: UpsertFoodArgs,
    notify: Notify,
    rec: SnapshotRecorder | None = None,
) -> dict[str, Any]:
    """Creates or edits the food. An edit that takes something away
    (``patch_takes_away``) raises ``_GuardNeededError`` unless it runs in the
    guard (``rec``), where it records the rows first."""
    if args.food_id and args.generic_food_id:
        raise service.FoodsInputError(
            "generic_food_id only applies when creating; use link_product to link an "
            "existing food."
        )
    kind = args.kind or "food"
    barcode: str | None = None
    if args.barcode is not None and args.barcode != "":
        barcode = food_source.normalize_barcode(args.barcode)
        if not barcode:
            raise service.FoodsInputError("Enter a valid barcode.")
    patch = _upsert_patch(args)
    purchase = _usual_purchase(
        args.given("usual_store_id"),
        args.usual_store_id,
        args.given("usual_amount") or args.given("usual_unit"),
        args.usual_amount,
        args.usual_unit,
    )
    if purchase is not None:
        await service.parse_usual_purchase(store, household_id, purchase)
        patch.usual_store_id = purchase.usual_store_id
        patch.usual_amount = purchase.usual_amount
    existing: service.Food | None = None
    if args.food_id:
        food = existing = await service.find_food_by_id(
            store, household_id, args.food_id
        )
        await service.assert_food_patch_valid(store, household_id, food.id, patch)
        if barcode:
            await service.assert_barcode_free(store, household_id, barcode, food.id)
    elif args.generic_food_id:
        plain = await service.find_food_by_id(store, household_id, args.generic_food_id)
        if args.kind and args.kind != plain.kind:
            raise service.FoodsInputError(
                f"Product kind must match {plain.name} ({plain.kind})."
            )
        await service.assert_food_patch_valid(store, household_id, None, patch)
        if barcode:
            await service.assert_barcode_free(store, household_id, barcode, None)
        food = await service.create_product(
            store,
            household_id,
            args.generic_food_id,
            args.name or "",
            {
                key: getattr(args, key)
                for key in (
                    "brand",
                    "default_unit",
                    "grams_per_each",
                    "grams_per_ml",
                    "calories",
                    "protein_g",
                    "carbs_g",
                    "fat_g",
                    "fiber_g",
                    "sugar_g",
                    "alcohol_g",
                    "caffeine_mg",
                    "nutrition_source",
                    "allergens",
                )
            },
            notify,
        )
    else:
        resolved = await service.find_upsert_food_by_name(
            store, household_id, kind, args.name or "", args.brand
        )
        target_id = resolved.food.id if resolved.food else None
        # The name found the food; it is not a rename (pass food_id to rename).
        if resolved.food is not None:
            existing = resolved.food
            patch.name = service.ABSENT
        await service.assert_food_patch_valid(store, household_id, target_id, patch)
        if barcode:
            await service.assert_barcode_free(store, household_id, barcode, target_id)
        if resolved.food is None and _on_similar(args) == "ask":
            branded = bool((resolved.brand and resolved.brand.strip()) or barcode)
            entries = await service.similar_foods_for_new_name(
                store, household_id, kind, resolved.name, branded=branded
            )
            if entries:
                raise service.SimilarFoodsError(entries)
        food = resolved.food or await service.insert_food(
            store,
            service.new_food(household_id, kind, resolved.name, brand=resolved.brand),
        )
    if existing is not None:
        # ``update_food``'s own locks, taken before the food is read to decide, so
        # no edit commits between that read (and the snapshot) and the write.
        archiving = patch.given("archived") and patch.archived is True
        food_id = existing.id

        async def plan() -> dict[str, FoodLock]:
            if archiving:
                return await service.archive_locks(store, household_id, [food_id])
            return {food_id: "no key update"}

        await service.lock_foods_until_stable(store, household_id, plan)
        existing = await service.find_food_by_id(store, household_id, food_id)
        aliases = (
            await store.list_aliases(household_id, existing.id)
            if patch.given("aliases") and patch.aliases is not None
            else []
        )
        if service.patch_takes_away(existing, aliases, patch):
            if rec is None:
                raise _GuardNeededError
            await _record_upsert(rec, store, household_id, existing, patch, barcode)
    saved = await service.update_food(store, household_id, food.id, patch)
    if barcode:
        await store.set_barcode(household_id, barcode, saved.id)
    return await service.food_payload_of(store, household_id, saved)


def _on_similar(args: UpsertFoodArgs) -> str:
    if args.new_food is True:
        return "create"
    return args.on_similar or "ask"


async def upsert_food(args: UpsertFoodArgs) -> object:
    ctx = current_context()

    async def write(
        rec: SnapshotRecorder, household_id: str, notify: Notify
    ) -> DestructiveWrite[dict[str, Any]]:
        payload = await _upsert(FoodsStore(rec.tx), household_id, args, notify, rec)
        return DestructiveWrite(
            value=payload, summary=_upsert_summary(payload["name"], _upsert_patch(args))
        )

    async def handle() -> ToolResult:
        person = await ctx.caller_actor()
        household_id = person.household_id
        queue = NotifyQueue(notifier_for(ctx.actor, household_id, person.user_id))
        undo: str | None = None
        try:
            try:
                async with run(ctx.actor) as tx:
                    payload = await _upsert(
                        FoodsStore(tx), household_id, args, queue.notify
                    )
            except _GuardNeededError:
                # Archiving or taking off an allergen or alias is the guard's.
                queue.discard()
                done = await run_destructive(ctx.caller, "upsert_food", write)
                if isinstance(done, Refused):
                    return done.result
                payload, undo = done.value, done.undo
        except service.SimilarFoodsError as err:
            queue.discard()
            structured = {
                "status": "similar_foods",
                "similar_foods": service.similar_foods_wire(err.entries),
                **dict.fromkeys(service.UPSERT_SIMILAR_PAYLOAD_KEYS),
            }
            return _text(service.similar_foods_text(err.entries), structured)
        except BaseException:
            queue.discard()
            raise
        await queue.flush()
        if args.generic_food_id or service.patch_moves_recipes(_upsert_patch(args)):
            await recipe_follow.after_food_write(
                ctx.actor, household_id, [payload["id"]]
            )
        text = (
            f"Saved {payload['name']}{service.id_tag(payload['id'], 'food_id')}"
            f"{service.food_reference_tags(payload)}"
        )
        if undo is not None:
            text = with_undo(text, undo)
        return _text(text, {"status": "ok", "similar_foods": [], **payload})

    return await ctx.analytics("upsert_food", handle, outcome=destructive_outcome)


async def _record_food_merge(
    rec: SnapshotRecorder,
    store: FoodsStore,
    household_id: str,
    keep: service.Food,
    drop: service.Food,
) -> None:
    """Every row a merge of ``drop`` into ``keep`` changes, before it runs
    (``recordFoodMerge``): the merge deletes nothing, so each is recorded as it
    was and undo puts each column back."""
    catalog = await service.list_foods(store, household_id)
    food_ids = list(
        dict.fromkeys(
            [keep.id, drop.id]
            + [
                row.id
                for row in catalog
                if drop.id in (row.generic_food_id, row.usual_product_id)
            ]
        )
    )
    await rec.capture_by_ids("foods", food_ids, "updated")
    barcodes = await store.list_barcodes(household_id, drop.id)
    await rec.capture_by_keys(
        "food_barcodes",
        [{"household_id": household_id, "barcode": b} for b in barcodes],
        "updated",
    )
    aliases = await store.list_aliases(household_id, drop.id)
    await rec.capture_by_keys(
        "food_aliases",
        [{"household_id": household_id, "alias": a} for a in aliases],
        "updated",
    )
    name_alias = service.normalize_food_name(drop.name)
    if (
        name_alias
        and name_alias != keep.normalized_name
        and await store.get_alias_food_id(household_id, name_alias) is None
    ):
        rec.inserted_keys(
            "food_aliases", [{"household_id": household_id, "alias": name_alias}]
        )
    ids = await store.merge_capture_ids(household_id, keep.id, drop.id)
    for table in ("fridge_items", "grocery_lines", "recipe_ingredients"):
        await rec.capture_by_ids(table, ids[table], "updated")
    on_keep = await store.list_overrides_by_food(household_id, keep.id)
    drop_rows = await store.list_overrides_by_food(household_id, drop.id)

    def same_add(a: dict[str, Any], b: dict[str, Any]) -> bool:
        return (
            a["action"] == "add"
            and b["action"] == "add"
            and a["recipe_id"] == b["recipe_id"]
            and a["user_id"] == b["user_id"]
        )

    def folded(row: dict[str, Any]) -> bool:
        return any(same_add(row, other) for other in on_keep)

    changed = [row for row in drop_rows if not folded(row)] + [
        other
        for other in on_keep
        if any(folded(row) and same_add(other, row) for row in drop_rows)
    ]
    await rec.capture_by_ids(
        "recipe_variant_overrides", [r["id"] for r in changed], "updated"
    )
    await rec.capture_by_ids(
        "recipe_variant_overrides",
        [r["id"] for r in drop_rows if folded(r)],
        "deleted",
    )
    await rec.capture_by_ids("stock_movements", ids["stock_movements"], "updated")
    await rec.capture_by_ids("meal_items", ids["meal_items"], "updated")
    await rec.capture_by_ids("member_dislikes", ids["member_dislikes"], "updated")
    # The merge archives the dropped food, which clears the dismissed notices on it.
    on_drop = dismissed_on("food", [drop.id])
    await capture_dismissals(
        rec, household_id, lambda d: on_drop(d) or d.related_key == drop.id
    )


async def merge_foods(args: MergeFoodsArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        async def write(
            rec: SnapshotRecorder, household_id: str, _notify: Notify
        ) -> DestructiveWrite[dict[str, Any]]:
            store = FoodsStore(rec.tx)
            keep = await service.get_food(store, household_id, args.keep_id)
            drop = await service.get_food(store, household_id, args.drop_id)
            # An unknown food is the merge's own error to raise.
            if keep is not None and drop is not None:
                # The rows it repoints, locked before it reads them to record.
                await kitchen.lock_food_refs(rec.tx, household_id, drop.id)
                await _record_food_merge(rec, store, household_id, keep, drop)
            saved = await service.merge_foods(
                store, household_id, args.keep_id, args.drop_id
            )
            payload = await service.food_payload_of(store, household_id, saved)
            dropped = drop.name if drop is not None else args.drop_id
            return DestructiveWrite(
                value=payload, summary=f"Merged {dropped} into {saved.name}"
            )

        done = await run_destructive(ctx.caller, "merge_foods", write)
        if isinstance(done, Refused):
            return done.result
        payload = done.value
        await recipe_follow.after_food_write(
            ctx.actor,
            await ctx.caller_household_id(),
            [args.keep_id, args.drop_id],
        )
        text = with_undo(
            f"Merged into {payload['name']}{service.id_tag(payload['id'], 'food_id')}",
            done.undo,
        )
        return _text(text, payload)

    return await ctx.analytics("merge_foods", handle, outcome=destructive_outcome)


async def link_product(args: LinkProductArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        person = await ctx.caller_actor()
        household_id = person.household_id
        queue = NotifyQueue(notifier_for(ctx.actor, household_id, person.user_id))
        try:
            async with run(ctx.actor) as tx:
                store = FoodsStore(tx)
                before = await service.get_food(
                    store, household_id, args.product_food_id
                )
                saved = await service.link_product(
                    store,
                    household_id,
                    args.product_food_id,
                    args.food_id,
                    queue.notify,
                )
                payload = await service.food_payload_of(store, household_id, saved)
        except BaseException:
            queue.discard()
            raise
        await queue.flush()
        await recipe_follow.after_food_write(
            ctx.actor,
            household_id,
            [
                args.product_food_id,
                args.food_id,
                None if before is None else before.generic_food_id,
            ],
        )
        verb = "Linked" if args.food_id else "Unlinked"
        text = f"{verb} {payload['name']}{service.food_reference_tags(payload)}"
        return _text(text, payload)

    return await ctx.analytics("link_product", handle)


async def set_usual_product(args: SetUsualProductArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        person = await ctx.caller_actor()
        household_id = person.household_id
        purchase = _usual_purchase(
            args.given("store_id"),
            args.store_id,
            args.given("amount") or args.given("unit"),
            args.amount,
            args.unit,
        )
        queue = NotifyQueue(notifier_for(ctx.actor, household_id, person.user_id))
        try:
            async with run(ctx.actor) as tx:
                store = FoodsStore(tx)
                saved = await service.set_usual_product(
                    store,
                    household_id,
                    args.food_id,
                    args.product_food_id,
                    purchase,
                    queue.notify,
                )
                payload = await service.food_payload_of(store, household_id, saved)
                bits = [f"Saved usual product for {payload['name']}"]
                if purchase is not None:
                    extras: list[str] = []
                    if args.store_id is not None:
                        stores = await kitchen.store_rows(store.tx, household_id)
                        name = next(
                            (
                                str(s["name"])
                                for s in stores
                                if str(s["id"]) == args.store_id
                            ),
                            args.store_id,
                        )
                        extras.append(f"store {name}")
                    if (
                        args.amount is not None
                        and args.unit is not None
                        and args.unit.strip() != ""
                    ):
                        extras.append(
                            f"usual amount {service.js(args.amount)} {args.unit}"
                        )
                    if extras:
                        bits.append(", ".join(extras))
        except BaseException:
            queue.discard()
            raise
        await queue.flush()
        await recipe_follow.after_food_write(
            ctx.actor, household_id, [args.food_id, args.product_food_id]
        )
        return _text(". ".join(bits), payload)

    return await ctx.analytics("set_usual_product", handle)


async def lookup_barcode(args: LookupBarcodeArgs) -> object:
    ctx = current_context()
    off_failure: list[str] = []

    async def handle() -> ToolResult:
        await ctx.actor_user_id(args.user_id)
        barcode = food_source.normalize_barcode(args.barcode)
        if not barcode:
            return _text(
                f'"{args.barcode}" is not a valid barcode (expected 8\u201314 digits). '
                "Double-check the number, or estimate the macros from the product "
                "description instead."
            )
        household_id = await ctx.caller_household_id()
        unit = await _alcohol_unit(ctx)
        not_ready = False
        try:
            food = await food_source.lookup_barcode(barcode)
        except food_source.OffCopyNotReadyError:
            not_ready = True
            food = None
        except Exception as err:
            category = categorize_error(err)
            off_failure.append(
                "external_api_error" if category == "unknown" else category
            )
            return _text(food_source.lookup_failure_text(err))
        if food is None and not_ready:
            try:
                async with run(ctx.actor) as tx:
                    hit = await service.household_barcode_hit(
                        FoodsStore(tx), household_id, barcode
                    )
                if hit is not None:
                    eff, food_id = hit
                    body = service.format_household_barcode_hit(
                        eff, barcode, _alcohol_line(eff.alcohol_g, unit)
                    )
                    return _text(f"{body}{service.id_tag(food_id, 'food_id')}")
            except Exception:  # noqa: S110 - never blocks a soft answer
                pass
            off_failure.append("external_api_error")
            return _text(food_source.STILL_LOADING)

        async def household_tag() -> str:
            try:
                async with run(ctx.actor) as tx:
                    food_id = await FoodsStore(tx).get_barcode_food_id(
                        household_id, barcode
                    )
            except Exception:
                return ""
            return service.id_tag(food_id, "food_id") if food_id else ""

        if food is None:
            miss = (
                f"No product found in Open Food Facts for barcode {barcode}. "
                "Ask the user what the product is, or estimate the macros, then log "
                "the meal."
            )
            return _text(f"{miss}{await household_tag()}")
        # Refresh the cached OFF facts on a household row filed under this barcode;
        # never creates a food or changes what a person entered.
        try:
            async with run(ctx.actor) as tx:
                refreshed = await service.refresh_food_quality_by_barcode(
                    FoodsStore(tx), household_id, barcode, food
                )
            # What Open Food Facts filled (nutrition) moves the recipes that read it.
            if refreshed is not None:
                await recipe_follow.after_food_write(
                    ctx.actor, household_id, [refreshed.id]
                )
        except Exception:  # noqa: S110 - must not change the lookup's answer
            pass
        body = food_source.format_food_result(
            food, _alcohol_line(food.get("alcohol_g"), unit)
        )
        return _text(f"{body}{await household_tag()}")

    def outcome(_: object) -> tuple[bool, str | None]:
        return (False, off_failure[0]) if off_failure else (True, None)

    return await ctx.analytics(
        "lookup_barcode", handle, args={"barcode": args.barcode}, outcome=outcome
    )


async def remove_usual(args: RemoveUsualArgs) -> object:
    ctx = current_context()

    async def handle() -> object:
        async def write(
            rec: SnapshotRecorder, household_id: str, _notify: Notify
        ) -> DestructiveWrite[dict[str, Any]]:
            store = FoodsStore(rec.tx)
            food = await service.get_food(store, household_id, args.food_id)
            if food is None or food.archived_at:
                raise service.FoodsInputError(
                    f"No food found with id {args.food_id}. Nothing was changed."
                )
            if food.generic_food_id:
                raise service.FoodsInputError(
                    f"{food.name} is a product of another food, not a usual. Pass the "
                    "plain food's id. Nothing was changed."
                )
            listed = await service.list_foods(store, household_id)
            products = [
                r for r in listed if r.generic_food_id == food.id and not r.archived_at
            ]
            # The food and every product that comes off its list: exactly the rows
            # remove_usual writes.
            await rec.capture_by_ids(
                "foods", [food.id, *(r.id for r in products)], "updated"
            )
            saved = await service.remove_usual(
                store, household_id, food.id, [r.id for r in products]
            )
            if service.live_product_ids(
                await service.list_foods(store, household_id), food.id
            ):
                raise service.UsualChangedError(
                    f"{food.name} changed while it was being removed from Usuals: a "
                    "product was filed under it or taken off it. Nothing was changed. "
                    "Try again."
                )
            changed = bool(products) or not service.same_but_updated_at(food, saved)
            count = len(products)
            taken = (
                f" ({count} product{'' if count == 1 else 's'} taken off it)"
                if count
                else ""
            )
            return DestructiveWrite(
                value={
                    "food_id": food.id,
                    "name": food.name,
                    "changed": changed,
                    "products_removed": [
                        {"id": r.id, "name": r.name} for r in products
                    ],
                },
                summary=f"Removed {food.name} from the Usuals list{taken}",
                changed=changed,
            )

        done = await run_destructive(ctx.caller, "remove_usual", write)
        if isinstance(done, Refused):
            return done.result
        value = done.value
        await recipe_follow.after_food_write(
            ctx.actor, await ctx.caller_household_id(), [args.food_id]
        )
        if not value["changed"]:
            text = f"{value['name']} is not on the Usuals list; nothing changed."
        else:
            off = value["products_removed"]
            came_off = (
                "; "
                + ", ".join(
                    f"{r['name']}{service.id_tag(r['id'], 'food_id')}" for r in off
                )
                + " came off its list"
                if off
                else ""
            )
            text = f"Removed {value['name']} from the Usuals list{came_off}."
        return _text(with_undo(text, done.undo), value)

    return await ctx.analytics("remove_usual", handle, outcome=destructive_outcome)


async def list_usuals(_args: ListUsualsArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        household_id = await ctx.caller_household_id()
        config = await household.config_wire(ctx.actor, household_id)
        async with run(ctx.actor) as tx:
            store = FoodsStore(tx)
            listed = await service.list_foods(store, household_id)
            stock = [
                service.StockRow(
                    str(r["kind"]), r["food_id"], float(r["amount"]), str(r["unit"])
                )
                for r in await kitchen.fridge_stock_rows(tx, household_id)
            ]
            stores = {
                str(s["id"]): str(s["name"])
                for s in await kitchen.store_rows(tx, household_id)
            }
            lines = [
                service.ListLine(r["food_id"], bool(r["checked"]))
                for r in await kitchen.grocery_line_food_rows(tx, household_id)
            ]
            dismissed = dismissed_key_set(await list_for_household(tx, household_id))
        weekday = int(config["restock_weekday"])
        today = profile.today_in_tz(str(config["effective_timezone"]))
        rows = service.usuals_list(
            listed, stock, stores, lines, dismissed, today, weekday
        )
        is_restock_day = service.is_restock_day_on(today, weekday)
        day_name = (
            service.WEEKDAY_NAMES[weekday]
            if 0 <= weekday < len(service.WEEKDAY_NAMES)
            else "Sunday"
        )
        enabled = bool(config["restock_enabled"])
        header = (
            f"Restock day is {day_name}; today is {today}"
            f"{' (restock day)' if is_restock_day else ''}."
            + (
                ""
                if enabled
                else " Automatic restock is off, so due usuals are not added to the "
                "list on their own."
            )
        )
        text = (
            f"{header} No usuals set up."
            if not rows
            else header + "\n" + "\n".join(service.usual_line(r) for r in rows)
        )
        return _text(
            text,
            {
                "restock_weekday": weekday,
                "restock_weekday_name": day_name,
                "today": today,
                "is_restock_day": is_restock_day,
                "restock_enabled": enabled,
                "usuals": rows,
            },
        )

    return await ctx.analytics("list_usuals", handle)


async def rate_product(args: RateProductArgs) -> object:
    ctx = current_context()

    async def handle() -> ToolResult:
        has_food = args.food_id is not None and args.food_id != ""
        has_barcode = args.barcode is not None and js_trim(args.barcode) != ""
        if has_food == has_barcode:
            raise ValueError("Pass exactly one of food_id or barcode.")
        household_id = await ctx.caller_household_id()
        if args.user_id is not None:
            await ctx.require_household_member_id(args.user_id)
        # Whose weights score the product: the member asked about, else the
        # caller; a household token has no choice of its own.
        actor = ctx.actor
        score_for = args.user_id or (
            actor.user_id if isinstance(actor, UserActor) else None
        )
        out = await service.rate_product(
            actor,
            household_id,
            food_id=args.food_id if has_food else None,
            barcode=args.barcode if has_barcode else None,
            score_for=score_for,
            only_member=args.user_id,
            shows_alcohol=await _alcohol_unit(ctx) is not None,
        )
        return _text(service.rate_product_text(out, has_food), out)

    return await ctx.analytics("rate_product", handle)


def register(mcp: FastMCP) -> None:
    mcp.add_tool(SEARCH_FOOD_SPEC.tool(SearchFoodArgs, search_food))
    mcp.add_tool(GET_FOOD_SPEC.tool(GetFoodArgs, get_food))
    mcp.add_tool(CONVERT_QUANTITY_SPEC.tool(ConvertQuantityArgs, convert_quantity))
    mcp.add_tool(UPSERT_FOOD_SPEC.tool(UpsertFoodArgs, upsert_food))
    mcp.add_tool(MERGE_FOODS_SPEC.tool(MergeFoodsArgs, merge_foods))
    mcp.add_tool(LINK_PRODUCT_SPEC.tool(LinkProductArgs, link_product))
    mcp.add_tool(SET_USUAL_PRODUCT_SPEC.tool(SetUsualProductArgs, set_usual_product))
    mcp.add_tool(LOOKUP_BARCODE_SPEC.tool(LookupBarcodeArgs, lookup_barcode))
    mcp.add_tool(REMOVE_USUAL_SPEC.tool(RemoveUsualArgs, remove_usual))
    mcp.add_tool(
        LIST_USUALS_SPEC.tool(
            ListUsualsArgs, list_usuals, widget_meta=RESTOCK_NUDGE_META
        )
    )
    mcp.add_tool(
        RATE_PRODUCT_SPEC.tool(
            RateProductArgs, rate_product, widget_meta=PRODUCT_SCORE_META
        )
    )
